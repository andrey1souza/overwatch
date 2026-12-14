/** OpenCode's V1 plugin must honor the TLC-derived result and guard observations through the real checker. */
import assert from 'node:assert/strict'
import test from 'node:test'
import { integrationHost } from './fixtures/integration-model-host.mjs'
import { conformanceTests } from './fixtures/model-conformance.mjs'

conformanceTests('opencode1')

test("opencode1 hands the model a failure its first edit made while the session's start check ran", async t => {
  const host = await integrationHost(t, 'opencode1')
  host.build(['broken'])
  await host.repair()
  host.overlap()
  await host.start()
  await host.read()
  assert(host.observation().contexts.some(text => text.includes('broken')), `the model never saw the failure: ${JSON.stringify(host.observation())}`)
})
