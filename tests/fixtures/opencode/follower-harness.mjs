// Unit harness for images/devkit/agents/plugins/mfr-follower.js: feeds it hook payloads and events
// recorded from the pinned OpenCode (follower-payloads.json) through a fake plugin context, with no
// OpenCode process. Runs under node, or under the pinned binary's own runtime (BUN_BE_BUN=1).
//
//   <runtime> follower-harness.mjs <plugin .mjs copy> <scenario.json> <out.json>
//
// scenario: {env, work, cwd, fs: "real"|"throw"|"unlinked", steps: [step...]}; a step is
//   {hook: "tool.execute.before"|"tool.execute.after"|"session.context", payload}
//   {event: {type, data}}       delivered on ctx.event.subscribe()
//   {write: {path, content}}    a file change between steps
// out: {setup, results: [{step, returned, threw, system}], cleanup}
import * as realFs from "node:fs"
import { pathToFileURL } from "node:url"

const [pluginPath, scenarioPath, outPath] = process.argv.slice(2)
const scenario = JSON.parse(realFs.readFileSync(scenarioPath, "utf8"))
const { create } = await import(pathToFileURL(pluginPath).href)

let fs = realFs
if (scenario.fs === "throw") {
  fs = new Proxy({}, { get: () => () => { throw new Error("injected fs failure") } })
} else if (scenario.fs === "unlinked") {
  // What a single-file bind mount shows after a host save by rename: the old inode, no links left.
  fs = { ...realFs, fstatSync: (fd) => { const st = realFs.fstatSync(fd); return { nlink: 0, size: st.size, isFile: () => st.isFile() } } }
}

const hooks = {}
const queue = []
const waiters = []
let closed = false
async function* stream() {
  for (;;) {
    while (queue.length) yield queue.shift()
    if (closed) return
    await new Promise((resolve) => waiters.push(resolve))
  }
}
const wake = () => { const w = waiters.shift(); if (w) w() }
const tick = () => new Promise((resolve) => setTimeout(resolve, 5))
const ctx = {
  app: { name: "cli", version: "2.4.4" },
  location: { directory: scenario.cwd },
  tool: { hook: async (name, fn) => { hooks["tool." + name] = fn } },
  session: { hook: async (name, fn) => { hooks["session." + name] = fn } },
  event: { subscribe: () => stream() },
}

const out = { setup: "ok", results: [], cleanup: "ok" }
let cleanup = null
try {
  const setup = create({ fs, env: scenario.env, work: scenario.work, pid: 4242 })
  cleanup = await setup(ctx)
} catch {
  out.setup = "threw"
}
for (const [index, step] of scenario.steps.entries()) {
  if (step.write) {
    realFs.writeFileSync(step.write.path, step.write.content)
    continue
  }
  if (step.event) {
    queue.push(step.event)
    wake()
    await tick()
    continue
  }
  const fn = hooks[step.hook]
  const payload = JSON.parse(JSON.stringify(step.payload))
  const result = { step: index, returned: "missing", threw: false }
  if (fn) {
    try {
      const value = await fn(payload)
      result.returned = value === undefined ? "undefined" : typeof value
    } catch {
      result.threw = true
    }
  }
  if (Array.isArray(payload.system)) result.system = payload.system
  out.results.push(result)
}
closed = true
wake()
await tick()
try {
  if (cleanup) await cleanup()
} catch {
  out.cleanup = "threw"
}
realFs.writeFileSync(outPath, JSON.stringify(out))
