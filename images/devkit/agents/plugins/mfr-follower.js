// mfr-follower: the dev kit's in-worker follower plugin (docs/agents-vm.md#follower-plugin).
//
// Installed as /etc/opencode/plugins/mfr-follower.js, the only directory the managed plugin.use
// policy loads plugins from. It does two things and nothing else:
//   - appends one JSON line per event of interest to MFR_LEDGER_DIR/<worker>.jsonl (the ledger),
//     including one "refusal" record per tool call the permission rules, the managed policies or a
//     headless run's auto-reject refused, and
//   - adds the standing-decisions file (MFR_DECISIONS_FILE) to the system prompt of every request.
// Rules: node built-ins only, so it loads offline; synchronous appends (O_APPEND); no network, no
// child process, no model call; every hook body catches everything and returns undefined, so the
// worker's run and exit code never depend on it. No experimental.idle hook (a throw there fails the
// run) and no permission hook: refusals are read from the tool.execute.after error and the
// permission.asked and session.tool.failed events, so the plugin can never change what is allowed.
// Never in the ledger: file contents, tool output text, prompts, model text, environment values, or
// absolute paths outside /work (one exception: the directory an external-directory refusal names,
// never a file under it). Errors are recorded as fixed codes, never as messages.
import * as nodeFs from "node:fs"
import { isAbsolute, join, relative, resolve } from "node:path"
import { createHash } from "node:crypto"

export const VERSION = "3" // 2: refusal records and the end record's refusals count; 3: the end record's retry_total
export const LINE_MAX = 4096
export const FILE_MAX = 16 * 1024 * 1024
export const DECISIONS_MAX = 8192
const CMD_MAX = 512
const SUBJECT_MAX = 300
const PENDING_MAX = 1000
const WORKER = /^[a-z0-9][a-z0-9-]{0,64}$/
const SHA = /^[0-9a-f]{40}([0-9a-f]{24})?$/
export const UNAVAILABLE = "STANDING DECISIONS unavailable"
const SHELL = new Set(["shell", "bash"])
const WRITES = new Set(["write", "edit", "patch", "multiedit"])
const SEARCHES = new Set(["grep", "glob"])

// OpenCode 2.4.6's rule matcher: * any run of characters, ? one, and a trailing " *" also matches
// the bare command. A refusal's rules are evaluated last-match-wins, as OpenCode does.
export function wildcard(text, pattern) {
  let re = pattern.replaceAll("\\", "/").replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*").replace(/\?/g, ".")
  if (re.endsWith(" .*")) re = re.slice(0, -3) + "( .*)?"
  return new RegExp("^" + re + "$", "s").test(text.replaceAll("\\", "/"))
}

// The deny rule that refused one of the resources, or null.
export function denyPattern(rules, permission, resources) {
  if (!Array.isArray(rules) || typeof permission !== "string" || !Array.isArray(resources)) return null
  for (const resource of resources) {
    if (typeof resource !== "string") continue
    const rule = rules.findLast((r) => r && typeof r.action === "string" && typeof r.resource === "string" &&
      wildcard(permission, r.action) && wildcard(resource, r.resource))
    if (rule && rule.effect === "deny") return rule.resource
  }
  return null
}

export function create({ fs = nodeFs, env = process.env, work = "/work", now = Date.now, pid = process.pid } = {}) {
  let worker = env.MFR_WORKER || ""
  let badName = false
  if (!WORKER.test(worker)) {
    badName = worker !== ""
    worker = "ctl-" + pid
  }
  const dir = env.MFR_LEDGER_DIR || join(work, ".mfr/ledger")
  const ledger = join(dir, worker + ".jsonl")
  let size = 0
  let seq = 0
  let capped = false

  function emit(record) {
    if (capped) return
    try {
      const head = { v: 1, t: now(), w: worker, s: record.s === undefined ? null : record.s, n: seq }
      const { s: _s, ...rest } = record
      let line = JSON.stringify({ ...head, ...rest }) + "\n"
      if (Buffer.byteLength(line) > LINE_MAX) line = JSON.stringify({ ...head, k: "error", where: "line-cap" }) + "\n"
      const bytes = Buffer.byteLength(line)
      if (size + bytes > FILE_MAX) {
        capped = true
        fs.appendFileSync(ledger, JSON.stringify({ ...head, k: "cap" }) + "\n")
        return
      }
      fs.appendFileSync(ledger, line)
      size += bytes
      seq += 1
    } catch {
      // A read-only or full ledger directory loses records, never the worker's run.
    }
  }

  function fail(where, s) {
    emit({ k: "error", s, where })
  }

  // Paths: relative to the worktree when inside it, absolute only under /work, otherwise left out.
  function place(cwd, p) {
    if (typeof p !== "string" || p === "") return null
    const abs = resolve(cwd, p)
    const rel = relative(cwd, abs)
    if (rel === "") return "."
    if (!rel.startsWith("..") && !isAbsolute(rel)) return rel
    return abs === work || abs.startsWith(work + "/") ? abs : null
  }

  function sha256(bytes) {
    return createHash("sha256").update(bytes).digest("hex")
  }

  // The decisions file as mfr-agent-workers reads it: open, fstat the same descriptor, read.
  // {state: "absent"} | {state: "ok", sha, text} | {state: "error", where}
  function decisions() {
    const path = env.MFR_DECISIONS_FILE
    if (!path) return { state: "absent" }
    let fd
    try {
      fd = fs.openSync(path, "r")
    } catch (error) {
      return error && error.code === "ENOENT" ? { state: "absent" } : { state: "error", where: "decisions-unreadable" }
    }
    try {
      const st = fs.fstatSync(fd)
      // A host save by rename leaves the single-file mount on the old inode, with no links left.
      if (st.nlink === 0) return { state: "error", where: "decisions-replaced" }
      if (!st.isFile()) return { state: "error", where: "decisions-unreadable" }
      const buffer = Buffer.alloc(DECISIONS_MAX + 1)
      let got = 0
      for (;;) {
        const n = fs.readSync(fd, buffer, got, buffer.length - got, null)
        if (n <= 0) break
        got += n
        if (got > DECISIONS_MAX) return { state: "error", where: "decisions-oversize" }
      }
      const bytes = buffer.subarray(0, got)
      let text
      try {
        text = new TextDecoder("utf-8", { fatal: true }).decode(bytes)
      } catch {
        return { state: "error", where: "decisions-encoding" }
      }
      return { state: "ok", sha: sha256(bytes), text }
    } catch {
      return { state: "error", where: "decisions-unreadable" }
    } finally {
      try {
        fs.closeSync(fd)
      } catch {}
    }
  }

  function decisionsKey(d) {
    return d.state === "ok" ? "ok:" + d.sha : d.state === "error" ? "error:" + d.where : "absent"
  }

  // The brief's hash: the first instructions entry of the brief config mfr-opencode exported.
  function briefSha() {
    try {
      const config = JSON.parse(fs.readFileSync(env.OPENCODE_CONFIG, "utf8"))
      const brief = Array.isArray(config.instructions) ? config.instructions[0] : null
      if (typeof brief !== "string") return null
      const st = fs.statSync(brief)
      if (!st.isFile() || st.size > 1024 * 1024) return null
      return sha256(fs.readFileSync(brief))
    } catch {
      return null
    }
  }

  // branch and head from the .git files alone (no git process): a worktree's .git file names its
  // gitdir, whose commondir holds the refs.
  function git(cwd) {
    const out = { branch: null, head: null }
    try {
      let at = cwd
      let gitdir = null
      for (let depth = 0; depth < 32; depth++) {
        const dotgit = join(at, ".git")
        try {
          const st = fs.statSync(dotgit)
          if (st.isDirectory()) gitdir = dotgit
          else {
            const m = /^gitdir: (.+)$/m.exec(fs.readFileSync(dotgit, "utf8"))
            if (m) gitdir = resolve(at, m[1].trim())
          }
        } catch {}
        if (gitdir || at === "/") break
        at = resolve(at, "..")
      }
      if (!gitdir) return out
      let common = gitdir
      try {
        common = resolve(gitdir, fs.readFileSync(join(gitdir, "commondir"), "utf8").trim())
      } catch {}
      const head = fs.readFileSync(join(gitdir, "HEAD"), "utf8").trim()
      if (SHA.test(head)) {
        out.head = head
        return out
      }
      if (!head.startsWith("ref: refs/")) return out
      const ref = head.slice(5)
      if (ref.length > 255 || ref.includes("..")) return out
      out.branch = ref.startsWith("refs/heads/") ? ref.slice(11) : ref
      for (const base of [gitdir, common]) {
        try {
          const value = fs.readFileSync(join(base, ref), "utf8").trim()
          if (SHA.test(value)) {
            out.head = value
            return out
          }
        } catch {}
      }
      try {
        for (const line of fs.readFileSync(join(common, "packed-refs"), "utf8").split("\n")) {
          const [value, name] = line.split(" ")
          if (name === ref && SHA.test(value)) {
            out.head = value
            break
          }
        }
      } catch {}
    } catch {}
    return out
  }

  const sessions = new Map() // id -> {ended, retry (since the last step), retry_total (this execution), refusals}
  const pending = new Map() // call id -> {t0, abs}
  const calls = new Map() // call id -> what a refusal record needs: {s, tool, subject, after, afterSeen, asked}
  const refused = new Set() // call ids already recorded, so a refusal is written once
  let lastDecisions = null
  let cwd = process.cwd()
  let opencode = null

  function session(s) {
    if (typeof s !== "string" || s === "") return null
    let state = sessions.get(s)
    if (state) return state
    state = { ended: false, retry: 0, retry_total: 0, refusals: 0 }
    sessions.set(s, state)
    try {
      const d = decisions()
      const g = git(cwd)
      emit({ k: "start", s, cwd: place(work, cwd) === null ? null : cwd, branch: g.branch, head: g.head,
             brief_sha256: briefSha(), decisions_sha256: d.state === "ok" ? d.sha : null, opencode, plugin: VERSION })
      if (lastDecisions === null) {
        lastDecisions = decisionsKey(d)
        if (d.state === "error") fail(d.where, s)
      }
    } catch {
      fail("start", s)
    }
    return state
  }

  function describe(tool, input, phase) {
    const out = {}
    if (!input || typeof input !== "object") return out
    if (SHELL.has(tool)) {
      const cmd = typeof input.command === "string" ? input.command : ""
      out.cmd = cmd.slice(0, CMD_MAX)
      if (cmd.length > CMD_MAX) out.cut = true
    } else if (WRITES.has(tool)) {
      out.op = tool
      const target = input.path ?? input.filePath
      if (typeof target === "string") {
        out.path = place(cwd, target)
        if (phase === "before") {
          try {
            out.existed = fs.existsSync(resolve(cwd, target))
          } catch {}
        }
      }
    } else if (tool === "read") {
      out.path = place(cwd, input.path ?? input.filePath)
    } else if (SEARCHES.has(tool)) {
      if (typeof input.pattern === "string") out.pattern_len = input.pattern.length
      if (typeof input.path === "string") out.path = place(cwd, input.path)
    }
    return out
  }

  // What a refusal names: the command, or the path as the ledger places it (null outside /work).
  function subject(tool, input) {
    if (!input || typeof input !== "object") return null
    if (SHELL.has(tool)) return typeof input.command === "string" ? input.command : null
    const target = input.path ?? input.filePath
    return typeof target === "string" ? place(cwd, target) : null
  }

  function track(call, s) {
    let c = calls.get(call)
    if (!c) {
      if (calls.size >= PENDING_MAX) calls.clear()
      c = { s, tool: null, subject: null, after: null, afterSeen: false, asked: null }
      calls.set(call, c)
    }
    return c
  }

  // One refusal record per refused call: on its session.tool.failed event, or at the end of its
  // session when that event never came. Fields come from the payloads only; the rules list is
  // used to name the deny rule and never written.
  function refuse(call, failedType) {
    if (refused.has(call)) return
    const c = calls.get(call)
    const tag = c && c.after ? c.after.tag : null
    const permissionTag = typeof tag === "string" && tag.startsWith("Permission.")
    let kind = null
    if (failedType === "permission.rejected" || permissionTag) {
      const permission = (c && c.after && c.after.permission) || (c && c.asked && c.asked.action) || null
      if (permission === "external_directory") kind = "external-directory"
      else if (tag === "Permission.BlockedError") kind = c.after.reason ? "policy" : "deny"
      else if ((c && c.asked) || permissionTag) kind = "ask-rejected"
      else kind = "other"
    } else if (failedType === "tool.execution" && c && c.tool !== null && !c.afterSeen) {
      kind = "unavailable" // a tool the config disables (webfetch, websearch, lsp) or that does not exist
    }
    calls.delete(call)
    if (kind === null) return
    if (refused.size >= PENDING_MAX) refused.clear()
    refused.add(call)
    const s = c ? c.s : null
    const state = session(s)
    const permission = c ? ((c.after && c.after.permission) || (c.asked && c.asked.action) || null) : null
    let text = c ? c.subject : null
    if (kind === "external-directory") {
      // The directory the request named (OpenCode's "<dir>/*"), never a file under it.
      const dirs = (c.asked && c.asked.resources) || (c.after && c.after.resources) || []
      text = typeof dirs[0] === "string" ? dirs[0] : null
    }
    const record = { k: "refusal", s, call: call.slice(0, 128), tool: c && c.tool !== null ? c.tool.slice(0, 64) : null, kind, permission: typeof permission === "string" ? permission.slice(0, 64) : null,
                     pattern: null, subject: null }
    if (kind === "deny" && c.after) {
      try {
        const p = denyPattern(c.after.rules, c.after.permission, c.after.resources)
        record.pattern = typeof p === "string" ? p.slice(0, SUBJECT_MAX) : null
      } catch {}
    }
    if (typeof text === "string") {
      record.subject = text.slice(0, SUBJECT_MAX)
      if (text.length > SUBJECT_MAX) record.cut = true
      record.untrusted = true
    }
    if (state) state.refusals += 1
    emit(record)
  }

  function before(ev) {
    try {
      const s = ev.sessionID
      session(s)
      const call = String(ev.id ?? ev.callID ?? "")
      const tool = String(ev.tool ?? "")
      if (pending.size >= PENDING_MAX) pending.clear()
      pending.set(call, { t0: now() })
      try {
        // A new call: a provider that reuses call ids still gets one refusal record per call.
        calls.delete(call)
        refused.delete(call)
        const c = track(call, s)
        c.tool = tool
        c.subject = subject(tool, ev.input)
      } catch {}
      emit({ k: "tool", s, phase: "before", call, tool, ...describe(tool, ev.input, "before") })
    } catch {
      fail("tool-before", ev && ev.sessionID)
    }
  }

  function after(ev) {
    try {
      const s = ev.sessionID
      session(s)
      const call = String(ev.id ?? ev.callID ?? "")
      const tool = String(ev.tool ?? "")
      const started = pending.get(call)
      pending.delete(call)
      try {
        if (ev.status === "completed") calls.delete(call)
        else {
          const c = track(call, s)
          if (c.tool === null) {
            c.tool = tool
            c.subject = subject(tool, ev.input)
          }
          c.afterSeen = true
          const inner = ev.error && typeof ev.error === "object" && ev.error.error && typeof ev.error.error === "object"
            ? ev.error.error : null
          if (inner && typeof inner._tag === "string") {
            c.after = { tag: inner._tag, permission: typeof inner.permission === "string" ? inner.permission : null,
                        resources: Array.isArray(inner.resources) ? inner.resources : null,
                        rules: Array.isArray(inner.rules) ? inner.rules : null, reason: typeof inner.reason === "string" }
          }
        }
      } catch {}
      const record = { k: "tool", s, phase: "after", call, tool, status: ev.status === "completed" ? "completed" : "error",
                       ms: started ? now() - started.t0 : null, ...describe(tool, ev.input, "after") }
      const result = ev.result && typeof ev.result === "object" ? ev.result : {}
      if (SHELL.has(tool)) {
        const output = result.output
        const exit = output && typeof output === "object" && Number.isInteger(output.exitCode) ? output.exitCode
          : Number.isInteger(result.metadata && result.metadata.exit) ? result.metadata.exit
          : Number.isInteger(result.exit) ? result.exit : null
        record.exit = exit
        const text = output && typeof output === "object" ? output.output : output
        record.out_bytes = typeof text === "string" ? Buffer.byteLength(text) : null
      } else if (WRITES.has(tool) && typeof record.path === "string") {
        try {
          record.bytes = fs.statSync(resolve(cwd, record.path)).size
        } catch {
          record.bytes = null
        }
      }
      emit(record)
    } catch {
      fail("tool-after", ev && ev.sessionID)
    }
  }

  function context(ev) {
    try {
      const s = ev.sessionID
      session(s)
      const d = decisions()
      if (Array.isArray(ev.system)) {
        if (d.state === "ok") {
          ev.system.push({ type: "text", text: "STANDING DECISIONS sha256:" + d.sha.slice(0, 12) +
            " (newest last; a decision newer than your brief wins over it)\n" + d.text })
        } else if (d.state === "error") {
          ev.system.push({ type: "text", text: UNAVAILABLE })
        }
      }
      const key = decisionsKey(d)
      if (key !== lastDecisions) {
        lastDecisions = key
        if (d.state === "error") fail(d.where, s)
        else emit({ k: "decisions", s, sha256: d.state === "ok" ? d.sha : null })
      }
    } catch {
      fail("context", ev && ev.sessionID)
    }
  }

  function end(s, outcome) {
    const state = session(s)
    if (!state || state.ended) return
    // A refused call whose session.tool.failed event never arrived is still recorded once.
    try {
      for (const [call, c] of [...calls]) {
        if (c.s === s && c.after && typeof c.after.tag === "string" && c.after.tag.startsWith("Permission.")) refuse(call, null)
      }
    } catch {
      fail("refusal", s)
    }
    state.ended = true
    const g = git(cwd)
    emit({ k: "end", s, outcome, head: g.head, commits_ahead: null, dirty_files: null, retry: state.retry,
           retry_total: state.retry_total, refusals: state.refusals })
  }

  function event(e) {
    try {
      const data = (e && (e.data || e.properties)) || {}
      const s = data.sessionID
      switch (e && e.type) {
        case "session.execution.started": {
          const state = session(s)
          if (state) {
            state.ended = false
            state.retry = 0
            state.retry_total = 0
            state.refusals = 0
          }
          break
        }
        case "permission.asked": {
          const source = data.source && typeof data.source === "object" ? data.source : {}
          if (source.type === "tool" && source.id !== undefined) {
            const c = track(String(source.id), s)
            c.asked = { action: typeof data.action === "string" ? data.action : null,
                        resources: Array.isArray(data.resources) ? data.resources : null }
          }
          break
        }
        case "session.tool.failed": {
          const error = data.error && typeof data.error === "object" ? data.error : {}
          if (data.id !== undefined) refuse(String(data.id), typeof error.type === "string" ? error.type : null)
          break
        }
        case "session.retry.scheduled": {
          const state = session(s)
          if (state) {
            state.retry += 1
            state.retry_total += 1 // a step resets retry, never this
          }
          break
        }
        case "session.step.ended": {
          const state = session(s)
          const tokens = (data.tokens && typeof data.tokens === "object") ? data.tokens : {}
          emit({ k: "step", s, tokens_in: Number.isFinite(tokens.input) ? tokens.input : null,
                 tokens_out: Number.isFinite(tokens.output) ? tokens.output : null, retry: state ? state.retry : 0 })
          if (state) state.retry = 0
          break
        }
        case "session.execution.succeeded":
          end(s, "succeeded")
          break
        case "session.execution.failed":
        case "session.execution.interrupted":
          end(s, "failed")
          break
      }
    } catch {
      fail("event", null)
    }
  }

  async function register(ctx, domain, name, fn) {
    try {
      await ctx[domain].hook(name, (ev) => {
        fn(ev)
        return undefined
      })
    } catch {
      fail("register-" + domain + "-" + name, null)
    }
  }

  return async function setup(ctx) {
    try {
      try {
        fs.mkdirSync(dir, { recursive: true })
        size = fs.existsSync(ledger) ? fs.statSync(ledger).size : 0
      } catch {}
      try {
        cwd = (ctx && ctx.location && ctx.location.directory) || process.cwd()
      } catch {}
      try {
        opencode = ctx && ctx.app && typeof ctx.app.version === "string" ? ctx.app.version : null
      } catch {}
      if (badName) fail("worker-name", null)
      await register(ctx, "tool", "execute.before", before)
      await register(ctx, "tool", "execute.after", after)
      await register(ctx, "session", "context", context)
      ;(async () => {
        try {
          for await (const e of ctx.event.subscribe()) event(e)
        } catch {
          fail("events", null)
        }
      })().catch(() => {})
    } catch {
      fail("setup", null)
    }
    return async () => {
      try {
        // A run that ended without a terminal event (killed before it could report) still gets an end.
        for (const [s, state] of sessions) if (!state.ended) end(s, "failed")
      } catch {}
    }
  }
}

export default { id: "mfr-follower", setup: create() }
