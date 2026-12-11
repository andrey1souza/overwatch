/**
 * Overwatch's shared checker for the in-process agent integrations. Each event goes to the project's watcher
 * daemon, engine/daemon.py, over its Unix socket, and the daemon answers it as engine/engine.py would, so every
 * integration reports exactly what the engine does. The first event of a project with no daemon starts one.
 *
 * Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
 */
import assert from "node:assert/strict"
import { execFile, spawn } from "node:child_process"
import { createHash } from "node:crypto"
import { mkdirSync, realpathSync, statSync } from "node:fs"
import { createConnection } from "node:net"
import { homedir } from "node:os"
import { isAbsolute, join } from "node:path"
import { setTimeout as delay } from "node:timers/promises"
import { fileURLToPath } from "node:url"

const DAEMON = fileURLToPath(new URL("./daemon.py", import.meta.url))
const TIMEOUT_MS = 550_000
// How long a client waits for a daemon it started to answer, and how often it tries the socket meanwhile, as
// engine/daemon.py's START_SECONDS and TICK_SECONDS say.
const START_MS = 10_000
const TICK_MS = 200
const GIT_TIMEOUT_MS = 10_000
// A Unix socket's address holds about a hundred bytes on macOS.
const SOCKET_BYTES = 104

/**
 * The fields of a harness event the checker reads, and only those, each checked: the event's name and the project
 * directory as non-empty strings, the session's ID and the tool's name as strings when given, and the tool's input
 * as it came. Throws a TypeError naming the field.
 */
function checkedPayload(payload) {
  if (payload === null || typeof payload !== "object") throw new TypeError(`the hook event is ${String(payload)}; pass an object`)
  const { hook_event_name: event, cwd, session_id: session } = payload
  if (typeof event !== "string" || event === "") throw new TypeError(`the hook event's name is ${String(event)}; set hook_event_name`)
  if (typeof cwd !== "string" || cwd === "") throw new TypeError(`the ${event} event's cwd is ${String(cwd)}; set it to the project's directory`)
  if (session !== undefined && typeof session !== "string") throw new TypeError(`the ${event} event's session_id is ${typeof session}; pass it as text`)
  const { tool_name: tool, tool_input: input } = payload
  if (tool !== undefined && typeof tool !== "string") throw new TypeError(`the ${event} event's tool_name is ${typeof tool}; pass it as text`)
  const checked = { hook_event_name: event, session_id: session, cwd, tool_name: tool, tool_input: input }
  if (payload.integration !== undefined) {
    if (typeof payload.integration !== "string") throw new TypeError(`integration is ${typeof payload.integration}; pass its name`)
    checked.integration = payload.integration
  }
  assert(checked.hook_event_name === event && checked.cwd === cwd, `checked event ${JSON.stringify(checked)} lost its name or cwd; copy both`)
  assert(Object.keys(checked).length === (payload.integration === undefined ? 5 : 6), `checked event has fields ${Object.keys(checked)}; forward only fields the checker reads`)
  return checked
}

/** A problem in overwatch's setup that stops a check, which the host tells the user rather than failing the hook. */
class SetupProblem extends Error {}

/** The system message a host shows the user for a problem that stopped overwatch, as engine/engine.py words it. */
function told(problem) {
  assert(problem instanceof SetupProblem, `told was given ${String(problem)}; pass the SetupProblem that stopped the check`)
  const output = { systemMessage: `overwatch: ${problem.message}` }
  assert(output.systemMessage.length > "overwatch: ".length, `system message ${output.systemMessage} says nothing`)
  return output
}

/**
 * The directory overwatch keeps its state and daemon sockets in, made when missing: given, the PLUGIN_DATA the
 * agent host passes, else ~/.cache/overwatch, as engine/sessions.py's data_root resolves it. A relative one, or one
 * another user owns or can write, is a SetupProblem, since a socket planted there could answer for overwatch.
 */
function dataRoot(given) {
  assert(given === undefined || typeof given === "string", `PLUGIN_DATA is ${typeof given}; the environment holds text`)
  if (given && !isAbsolute(given))
    throw new SetupProblem(`PLUGIN_DATA is ${JSON.stringify(given)}, not an absolute path; set it to the plugin's data directory`)
  const chosen = given || join(homedir(), ".cache", "overwatch")
  mkdirSync(chosen, { recursive: true, mode: 0o700 })
  const root = realpathSync(chosen)
  const status = statSync(root)
  if (status.uid !== process.getuid() || (status.mode & 0o022) !== 0)
    throw new SetupProblem(`data directory ${root} is owned or writable by another user; set PLUGIN_DATA to a directory only you can write`)
  assert(isAbsolute(root) && status.isDirectory(), `data root ${root} is not an absolute directory`)
  return root
}

/** The root of the git repository holding cwd, with its links resolved; undefined outside one. */
function repositoryOf(cwd) {
  assert(typeof cwd === "string" && cwd !== "", `repositoryOf was given ${String(cwd)}; pass the event's directory`)
  assert(Number.isFinite(GIT_TIMEOUT_MS) && GIT_TIMEOUT_MS > 0, `git timeout ${GIT_TIMEOUT_MS}ms must be positive`)
  return new Promise(resolve => {
    execFile("git", ["rev-parse", "--show-toplevel"], { cwd, timeout: GIT_TIMEOUT_MS }, (error, stdout) => {
      resolve(error ? undefined : realpathSync(stdout.trim()))
    })
  })
}

/** Where the daemon for project listens in root, named as engine/daemon.py's socket_path names it. */
function socketPath(project, root) {
  assert(isAbsolute(project) && isAbsolute(root), `project ${project} or data directory ${root} is relative; resolve both`)
  const digest = createHash("sha256").update(project, "utf8").digest("hex").slice(0, 20)
  const path = join(root, `daemon-${digest}.sock`)
  assert(Buffer.byteLength(path) < SOCKET_BYTES, `daemon socket ${path} is too long for a Unix socket address; use a shorter data directory`)
  return path
}

/** The first line of text, a daemon's reply, as the JSON object it holds; throws naming path when it holds none. */
function replyOf(text, path) {
  assert(typeof text === "string", `the daemon at ${path} sent ${typeof text}; read its reply as text`)
  assert(typeof path === "string" && path.endsWith(".sock"), `replyOf was given ${String(path)}; name the daemon's socket`)
  const line = text.split("\n")[0]
  let reply
  try {
    reply = JSON.parse(line)
  } catch (error) {
    throw new Error(`the overwatch daemon at ${path} replied ${JSON.stringify(line)}, which is not JSON: ${error.message}; restart it`)
  }
  if (reply === null || typeof reply !== "object" || Array.isArray(reply))
    throw new Error(`the overwatch daemon at ${path} replied ${line}, not an object; restart it`)
  return reply
}

/**
 * Sends request to the daemon at path and resolves to its reply, or to undefined when no daemon listens there.
 * Rejects when the daemon takes longer than timeout or replies with anything but a JSON object.
 */
function exchange(path, request, timeout) {
  assert(typeof request?.op === "string", `request ${JSON.stringify(request)} names no op; ask for one`)
  assert(Number.isFinite(timeout) && timeout > 0, `timeout ${timeout}ms must be a positive number; pass it in milliseconds`)
  return new Promise((resolve, reject) => {
    const socket = createConnection({ path })
    let received = ""
    socket.setEncoding("utf8")
    socket.setTimeout(timeout, () => socket.destroy(new Error(`overwatch check timed out after ${timeout}ms; raise the timeout or speed up the project's checks`)))
    socket.on("connect", () => socket.write(JSON.stringify(request) + "\n"))
    socket.on("data", chunk => {
      received += chunk
      if (received.includes("\n")) socket.end()
    })
    socket.on("error", error => {
      if (error.code === "ENOENT" || error.code === "ECONNREFUSED") resolve(undefined)
      else reject(error)
    })
    socket.on("close", hadError => {
      if (hadError) return
      try {
        resolve(replyOf(received, path))
      } catch (error) {
        reject(error)
      }
    })
  })
}

/**
 * Starts a daemon for project in a session of its own, with the python3 on PATH and the agent's environment, so it
 * outlives this process, which does not wait for it.
 */
function startDaemon(project, root) {
  assert(isAbsolute(project) && isAbsolute(root), `cannot start a daemon for ${project} with data in ${root}; resolve both`)
  assert(DAEMON.endsWith("daemon.py"), `the daemon is ${DAEMON}, not engine/daemon.py; resolve it beside this file`)
  const child = spawn("python3", [DAEMON, "serve", project, "--data", root], { detached: true, stdio: "ignore", env: process.env })
  child.on("error", error => console.error(`overwatch: could not start the daemon for ${project}: ${error.message}`))
  child.unref()
}

/**
 * The reply of project's daemon to request, starting one when none answers, as engine/daemon.py's ask does; a
 * SetupProblem when none answers within START_MS of starting it.
 */
async function ask(project, root, request, timeout) {
  assert(typeof request?.op === "string" && typeof request.event === "object", `ask was given ${JSON.stringify(request)}; send the daemon an event`)
  const path = socketPath(project, root)
  assert(path.startsWith(root), `daemon socket ${path} is outside ${root}`)
  for (let waited = -TICK_MS; waited <= START_MS; waited += TICK_MS) {
    const reply = await exchange(path, request, timeout)
    if (reply !== undefined) return reply
    if (waited < 0) startDaemon(project, root)
    await delay(TICK_MS)
  }
  throw new SetupProblem(`no overwatch daemon answered at ${path} within ${START_MS / 1000}s; run ${DAEMON} serve ${project} to see why`)
}

/** The hook output in reply, project's daemon's answer to an event, or the SetupProblem it gave instead. */
function outputOf(reply, project) {
  assert(reply !== null && typeof reply === "object", `the daemon for ${project} replied ${String(reply)}`)
  if ("error" in reply) throw new SetupProblem(`the overwatch daemon for ${project} refused the event: ${reply.error}`)
  const { output } = reply
  if (output === null || typeof output !== "object" || Array.isArray(output))
    throw new SetupProblem(`the overwatch daemon for ${project} answered ${JSON.stringify(reply)} with no hook output; restart it`)
  assert(!("error" in reply), `the daemon for ${project} gave both an error and hook output`)
  return output
}

/**
 * Runs overwatch's checker on one harness event and resolves to its hook output. Private to this module, which
 * calls it only through serialChecker. The project's daemon answers the event; an event outside any git repository,
 * which overwatch does not check, gets no answer, and a problem in overwatch's setup is told as a system message.
 */
async function runCheck(payload, timeout = TIMEOUT_MS) {
  const event = checkedPayload(payload)
  assert(Number.isFinite(timeout) && timeout > 0, `timeout ${timeout}ms must be a positive number; pass it in milliseconds`)
  const project = await repositoryOf(event.cwd)
  const output = project === undefined ? {} : await answered(event, project, timeout)
  assert(output !== null && typeof output === "object", `the ${event.hook_event_name} event was answered with ${String(output)}; give hook output`)
  return output
}

/**
 * The hook output project's daemon gives event, which comes from inside project, or the system message for the
 * problem in overwatch's setup that stopped it.
 */
async function answered(event, project, timeout) {
  assert(isAbsolute(project), `answered was given project ${project}; pass the repository root git named`)
  assert(typeof event.cwd === "string", `the ${event.hook_event_name} event has no cwd; check it before answering`)
  try {
    const request = { op: "event", event: { ...event, cwd: realpathSync(event.cwd) } }
    return outputOf(await ask(project, dataRoot(process.env.PLUGIN_DATA), request, timeout), project)
  } catch (problem) {
    if (problem instanceof SetupProblem) return told(problem)
    throw problem
  }
}

/** Serialize checks because several tools may finish in parallel and share one cached session result. */
export function serialChecker(check = runCheck) {
  assert(typeof check === "function", `serialChecker was given ${typeof check}; pass a function from payload to output`)
  assert(check.length <= 2, `check takes ${check.length} arguments; serialChecker passes only the payload`)
  let tail = Promise.resolve()
  return payload => {
    // Let the backend decide protection before joining a long-running check.
    // Protected calls still take its session lock; ordinary calls need no state.
    if (payload.hook_event_name === "PreToolUse") return check(payload)
    const current = tail.then(() => check(payload), () => check(payload))
    tail = current.catch(() => undefined)
    return current
  }
}

/** The text a hook output adds to the agent's context, if any. */
export function contextOf(output) {
  assert(output === undefined || output === null || typeof output === "object", `hook output ${String(output)} is not an object; pass the checker's JSON`)
  const context = output?.hookSpecificOutput?.additionalContext
  assert(context === undefined || typeof context === "string", `additionalContext is ${typeof context}; the checker writes it as text`)
  return context
}

/** A pre-tool permission decision is separate from a completion decision or a notification. */
export function deniedAction(output) {
  const permission = output?.hookSpecificOutput
  const reason = permission?.permissionDecision === "deny"
    ? permission.permissionDecisionReason ?? "overwatch: relevant checks block this protected action"
    : undefined
  assert(reason !== "", `the checker denied the call with reason ${JSON.stringify(reason)}; give permissionDecisionReason text`)
  assert((reason !== undefined) === (permission?.permissionDecision === "deny"), `decision ${permission?.permissionDecision} gave reason ${reason}; give one only for deny`)
  return reason
}
