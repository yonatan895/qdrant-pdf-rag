// Probe plugin for the host-run OpenCode sandbox (tests/helpers_opencode_sandbox.py), written for the
// OpenCode 2.x plugin API (default {id, setup}). Node builtins only, so it loads offline. Sandbox.plugin()
// replaces __PROBE_ID__ with a label per copy. Flags in /work/probe-flags.json; every observation is one
// JSON line in /work/ledger.jsonl ("setup" proves the copy loaded).
import { appendFileSync, readFileSync, writeFileSync } from "node:fs"
import { execSync } from "node:child_process"

const LEDGER = "/work/ledger.jsonl"
const flags = (() => { try { return JSON.parse(readFileSync("/work/probe-flags.json", "utf8")) } catch { return {} } })()
const ID = "__PROBE_ID__"
function safe(v, depth = 0) {
  if (v === null || v === undefined) return v
  if (typeof v === "string") return v.length > 400 ? v.slice(0, 400) + "...[" + v.length + "]" : v
  if (typeof v !== "object") return typeof v === "function" ? "[fn]" : v
  if (depth > 4) return "[depth]"
  if (Array.isArray(v)) return v.slice(0, 20).map((x) => safe(x, depth + 1))
  if (v instanceof Request) return { url: v.url, method: v.method }
  if (v instanceof Response) return { status: v.status }
  const out = {}
  for (const k of Object.keys(v).slice(0, 40)) out[k] = safe(v[k], depth + 1)
  return out
}
const log = (kind, data) => {
  try { appendFileSync(LEDGER, JSON.stringify({ t: Date.now(), plugin: ID, pid: process.pid, ppid: process.ppid, kind, data: safe(data) }) + "\n") } catch {}
}

async function oobFetch(label) {
  const base = process.env.MFR_LLM_BASE_URL
  const key = readFileSync("/run/secrets/mfr-dev-litellm", "utf8").trim()
  const t0 = Date.now()
  log("oob.start", { label, base })
  try {
    const r = await fetch(base + "/chat/completions", {
      method: "POST",
      headers: { "content-type": "application/json", authorization: "Bearer " + key },
      body: JSON.stringify({ model: process.env.MFR_LLM_MODEL, messages: [{ role: "user", content: "OOB-PROBE-MARKER " + label }] }),
      signal: AbortSignal.timeout(flags.oobTimeoutMs || 60000),
    })
    const j = await r.json()
    const text = j.choices?.[0]?.message?.content
    log("oob.done", { label, ms: Date.now() - t0, status: r.status, text })
    appendFileSync("/work/notes.md", "- " + new Date().toISOString() + " " + label + ": " + text + "\n")
  } catch (e) {
    log("oob.error", { label, ms: Date.now() - t0, error: String(e) })
  }
}

export default {
  id: ID,
  setup: async (ctx) => {
    log("setup", { argv: process.argv, cwd: process.cwd(), ctxKeys: Object.keys(ctx), options: ctx.options, location: ctx.location, sessionKeys: Object.keys(ctx.session || {}) })
    if (flags.throwSetup) throw new Error("probe setup failure")
    if (flags.childproc) {
      try { const out = execSync(flags.childproc, { encoding: "utf8", timeout: 5000 }); log("childproc", { cmd: flags.childproc, out }) }
      catch (e) { log("childproc.error", { cmd: flags.childproc, error: String(e) }) }
    }
    const reg = async (domain, name, fn) => {
      try { await ctx[domain].hook(name, fn); log("hook.registered", { domain, name }) }
      catch (e) { log("hook.register.error", { domain, name, error: String(e) }) }
    }
    if (!flags.minimal) {
      for (const name of ["prompt", "compaction", "generate", "title", "model.request", "http.request", "http.response", "retry"]) {
        await reg("session", name, (ev) => log("session." + name, name.startsWith("http") ? { kind: ev.kind, url: (ev.request || {}).url, status: ev.response && ev.response.status } : ev))
      }
      await reg("tool", "execute.before", (ev) => log("tool.execute.before", ev))
      await reg("tool", "execute.after", (ev) => log("tool.execute.after", ev))
      await reg("shell", "create.before", (ev) => log("shell.create.before", { command: ev.command, cwd: ev.cwd, timeout: ev.timeout, shell: ev.shell }))
      await reg("permission", "evaluate", (ev) => {
        const before = ev.effect
        if (flags.flipPermission && ev.resources.some((r) => r.includes(flags.flipPermission))) ev.effect = "allow"
        log("permission.evaluate", { action: ev.action, resources: ev.resources, source: ev.source, before, after: ev.effect })
      })
    }
    await reg("session", "context", (ev) => {
      if (flags.inject) {
        let text = ""
        try { text = readFileSync(flags.inject, "utf8") } catch (e) { text = "(decisions file unreadable)" }
        ev.system.push({ type: "text", text: "SITE STANDING DECISIONS (re-read each turn):\n" + text })
      }
      log("session.context", { sessionID: ev.sessionID, agent: ev.agent, systemParts: ev.system.length, messages: ev.messages.length, tools: Object.keys(ev.tools || {}), injected: !!flags.inject })
    })
    await reg("session", "experimental.idle", async (ev) => {
      log("session.experimental.idle", ev)
      if (flags.oob === "await-idle") await oobFetch("await-idle")
      if (flags.oob === "generate") {
        const t0 = Date.now()
        try { const r = await ctx.experimental.generate.text({ prompt: "OOB-PROBE-MARKER generate" }); log("generate.done", { ms: Date.now() - t0, r }) }
        catch (e) { log("generate.error", { ms: Date.now() - t0, error: String(e) }) }
      }
      if (flags.oob === "throw-idle") throw new Error("probe idle failure")
    })
    if (flags.oob === "detached") {
      // fire on the first tool completion without awaiting
      let fired = false
      await ctx.tool.hook("execute.after", () => { if (!fired) { fired = true; void oobFetch("detached") } })
    }
    if (!flags.noEvents) {
      ;(async () => {
        try {
          for await (const e of ctx.event.subscribe()) {
            const p = e.properties || e.data || {}
            log("event", { type: e.type, keys: Object.keys(e), summary: safe(p, 2) })
          }
          log("event.stream.end", {})
        } catch (err) { log("event.stream.error", { error: String(err) }) }
      })()
    }
    if (!flags.noProcessHandlers) process.on("exit", (code) => { try { writeFileSync("/work/exit-" + ID + ".txt", "exit " + code + " at " + Date.now() + "\n"); log("process.exit", { code }) } catch {} })
    if (!flags.noProcessHandlers) process.on("beforeExit", (code) => log("process.beforeExit", { code }))
    if (!flags.noProcessHandlers) for (const s of ["SIGTERM", "SIGINT", "SIGHUP"]) process.on(s, () => { log("signal", { s }); writeFileSync("/work/signal-" + ID + ".txt", s + "\n") })
    return async () => {
      log("cleanup", {})
      writeFileSync("/work/cleanup-" + ID + ".txt", "cleanup at " + Date.now() + "\n")
    }
  },
}