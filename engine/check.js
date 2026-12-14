/**
 * Overwatch's shared checker for the in-process agent integrations. Each event goes to the project's watcher
 * daemon, engine/daemon.py, over its Unix socket, and the daemon answers it as engine/engine.py would, so every
 * integration reports exactly what the engine does. Each project is connected to once, as the Claude client does,
 * through engine/daemon.py's connect, which finds the project and its socket and starts a daemon when none runs.
 *
 * Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
 */
import assert from "node:assert/strict"
import { execFile } from "node:child_process"
import { realpathSync } from "node:fs"
import { createConnection } from "node:net"
import { isAbsolute } from "node:path"
import { fileURLToPath } from "node:url"

const DAEMON = fileURLToPath(new URL("./daemon.py", import.meta.url))
const TIMEOUT_MS = 550_000
// How long connecting may take, starting the daemon included, as hooks/daemon.ts allows.
const CONNECT_MS = 30_000
// The project and socket each directory, in each data directory, was last connected to.
const LINKS = new Map()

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
 * The project holding cwd and the socket its daemon answers on, as engine/daemon.py's connect names them once a
 * daemon runs there, started when none was; undefined outside a git repository, which overwatch does not check. It
 * runs the python3 on where.env's PATH, with where.env as its environment and where.data, when given, as its data
 * directory; a problem in overwatch's setup that connect reports is a SetupProblem.
 */
function connected(cwd, where) {
  assert(typeof cwd === "string" && cwd !== "", `connected was given ${String(cwd)}; pass the event's directory`)
  assert(where.data === undefined || typeof where.data === "string", `the data directory is ${typeof where.data}; the environment holds text`)
  const argv = [DAEMON, "connect", cwd, ...(where.data ? ["--data", where.data] : [])]
  return new Promise((resolve, reject) => {
    execFile("python3", argv, { env: where.env, encoding: "utf8", timeout: CONNECT_MS }, (error, stdout, stderr) => {
      if (error) return reject(new SetupProblem(`python3 ${argv.join(" ")} failed: ${(stderr || error.message).trim()}`))
      let found
      try {
        found = JSON.parse(stdout)
      } catch (problem) {
        return reject(new SetupProblem(`python3 ${DAEMON} connect printed ${JSON.stringify(stdout)}, not JSON: ${problem.message}`))
      }
      if (typeof found?.error === "string") return reject(new SetupProblem(found.error))
      if (found?.project === undefined) return resolve(undefined)
      assert(isAbsolute(found.project) && isAbsolute(found.socket ?? ""), `daemon.py connect named ${stdout.trim()}; it names absolute paths`)
      resolve({ project: found.project, socket: found.socket })
    })
  })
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
 * The reply of the daemon for event's directory to event, with the project it checks, connecting when the directory
 * has no link yet or its daemon has stopped since; undefined outside a git repository.
 */
async function ask(event, where, timeout) {
  assert(typeof event?.cwd === "string" && typeof event.hook_event_name === "string", `ask was given ${JSON.stringify(event)}; send the daemon an event`)
  assert(Number.isFinite(timeout) && timeout > 0, `timeout ${timeout}ms must be a positive number; pass it in milliseconds`)
  const key = `${where.data ?? ""}\0${event.cwd}`
  for (const fresh of [false, true]) {
    const link = !fresh && LINKS.has(key) ? LINKS.get(key) : await connected(event.cwd, where)
    if (link === undefined) return undefined
    LINKS.set(key, link)
    const reply = await exchange(link.socket, { op: "event", event: { ...event, cwd: realpathSync(event.cwd) } }, timeout)
    if (reply !== undefined) return { project: link.project, reply }
  }
  LINKS.delete(key)
  throw new SetupProblem(`no overwatch daemon answered for ${event.cwd} just after daemon.py connect started one; run ${DAEMON} connect ${event.cwd} to see why`)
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
 * Runs overwatch's checker on one harness event and resolves to its hook output, with the daemon's data directory
 * and environment where says: the data directory, or undefined for ~/.cache/overwatch, and the environment its
 * daemon starts with. The project's daemon answers the event; an event outside any git repository, which overwatch
 * does not check, gets no answer, and a problem in overwatch's setup is told as a system message.
 */
async function checkIn(where, payload, timeout) {
  assert(where !== null && typeof where === "object" && typeof where.env === "object", `checkIn was given ${String(where)}; give it data and env`)
  const event = checkedPayload(payload)
  assert(Number.isFinite(timeout) && timeout > 0, `timeout ${timeout}ms must be a positive number; pass it in milliseconds`)
  const output = await answered(event, where, timeout)
  assert(output !== null && typeof output === "object", `the ${event.hook_event_name} event was answered with ${String(output)}; give hook output`)
  return output
}

/**
 * The checker as an agent host runs it, with the daemon's data directory from the PLUGIN_DATA the host passes and
 * the host's own environment, each read when the event comes. Private to this module, which calls it only through
 * serialChecker.
 */
function runCheck(payload, timeout = TIMEOUT_MS) {
  assert(payload !== undefined, "runCheck was given no event; pass the harness event")
  assert(process.env !== null && typeof process.env === "object", `process.env is ${String(process.env)}, not an object; the daemon starts with this process's environment`)
  return checkIn({ data: process.env.PLUGIN_DATA, env: process.env }, payload, timeout)
}

/**
 * A check for serialChecker whose daemon keeps its state and socket in data and starts with env, whatever this
 * process's own environment says, so several checkers can run side by side in one process.
 */
export function daemonCheck({ data, env }) {
  assert(typeof data === "string" && isAbsolute(data), `daemonCheck was given the data directory ${String(data)}; pass an absolute path`)
  assert(env !== null && typeof env === "object" && typeof env.PATH === "string", `daemonCheck was given an environment with no PATH; python3 is found on it`)
  return payload => checkIn({ data, env }, payload, TIMEOUT_MS)
}

/**
 * The hook output the daemon for event's directory gives event, nothing outside a git repository, or the system
 * message for the problem in overwatch's setup that stopped it.
 */
async function answered(event, where, timeout) {
  assert(typeof event.cwd === "string", `the ${event.hook_event_name} event has no cwd; check it before answering`)
  assert(typeof where?.env === "object", `answered was given ${String(where)}; give it data and env`)
  try {
    const asked = await ask(event, where, timeout)
    return asked === undefined ? {} : outputOf(asked.reply, asked.project)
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
