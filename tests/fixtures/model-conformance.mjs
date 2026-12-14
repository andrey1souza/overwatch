/** Registers a test for each TLC-derived check trace, replayed through one real integration and the shared checker. */
import assert from 'node:assert/strict'
import { describe, it } from 'node:test'
import { availableParallelism } from 'node:os'
import { readFileSync } from 'node:fs'
import { integrationHost } from './integration-model-host.mjs'

const traces = JSON.parse(readFileSync(new URL('./model-traces.json', import.meta.url), 'utf8')).filter(trace => trace.kind === 'check')

/**
 * One test per check trace for the integration kind, run side by side, as many at once as this machine has cores,
 * since each has its own project, data directory and daemon. Each kind is in a node test file of its own, so the
 * kinds run in parallel too.
 */
export function conformanceTests(kind) {
  assert(['pi', 'opencode1', 'opencode2'].includes(kind), `conformanceTests was given ${kind}; name an integration integrationHost builds`)
  assert(traces.length > 0, `model-traces.json has ${traces.length} check traces; regenerate it from the model`)
  describe(`${kind} model conformance`, { concurrency: availableParallelism() }, () => {
    for (const trace of traces) {
      it(trace.name, async t => {
        const host = await integrationHost(t, kind)
        let version = 0, first = true
        for (let index = 0; index < trace.events.length; index++) {
          const event = trace.events[index], expected = trace.expected[index + 1]
          // The agent starts an edit with its editing tool, whose before-tool hook runs before the tool changes anything.
          if (event === 'Edit') await host.repair()
          if (event === 'Edit' || event === 'Move') {
            version++
            if (first && trace.name.includes('during initial check')) host.overlap()
            else host.edit(version)
            if (event === 'Move') host.move()
          }
          if (event === 'Build') host.build(trace.truth[version])
          if (event === 'Read') {
            await (first ? host.start() : host.read())
            first = false
          }
          if (event === 'Complete') assert.equal(await host.complete(), expected.guarded, `completion at ${index + 1}`)
          if (event !== 'Read' && event !== 'Complete') continue
          const denied = await host.publish()
          assert.equal(denied, expected.guarded, `publication at ${index + 1}: ${JSON.stringify(host.report())}`)
          assert.deepEqual(host.report().failures, expected.failures, `reported failures at ${index + 1}`)
        }
      })
    }
  })
}
