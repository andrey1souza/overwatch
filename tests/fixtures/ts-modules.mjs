/**
 * Lets Node load the Claude Code plugin's TypeScript modules as Claude Code does: Node strips their types, and this
 * resolves their extensionless relative imports, such as './assert', to the .ts file beside them.
 */
import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'

assert.equal(typeof registerHooks, 'function', `Node ${process.version} has no module.registerHooks; use Node 22.18 or later`)
registerHooks({
  resolve(specifier, context, nextResolve) {
    const isPluginImport = specifier.startsWith('.') && context.parentURL?.endsWith('.ts') && !/\.[cm]?[jt]s$/.test(specifier)
    return nextResolve(isPluginImport ? `${specifier}.ts` : specifier, context)
  },
})
