#!/usr/bin/env node
/**
 * Zero-dependency, ultra-low-memory stdio MCP supervisor proxy for optogram.
 *
 * - Keeps the host's stdio connection permanently alive across `optogram update`
 *   and runtime rebuilds by hot-reloading the Python `optogram.mcp_server` worker
 *   when `install-state.json` changes.
 * - Caches `initialize` + `tools/list` responses on disk keyed by
 *   `install-state.json` stamp so idle workspaces answer startup handshakes in
 *   <1ms without spawning Python.
 * - Automatically puts idle Python workers to sleep after inactivity and wakes
 *   them transparently on the next `tools/call` (eliminating ~145 MB/workspace
 *   idle RAM and 7-way update storms).
 */

import { spawn } from "node:child_process"
import { mkdirSync, readFileSync, renameSync, statSync, writeFileSync } from "node:fs"
import path from "node:path"
import readline from "node:readline"

const root = path.resolve(process.env.OPTOGRAM_HOME || process.cwd())
const stateFile = path.join(root, "install-state.json")
const cacheFile = path.join(root, "cache", "mcp-catalog-cache.json")
const pollMs = Math.max(200, Number(process.env.OPTOGRAM_PROXY_POLL_MS || 3000))
const idleMs = Math.max(0, Number(process.env.OPTOGRAM_PROXY_IDLE_MS ?? 180000))
const catalogIdleMs = Math.max(0, Number(process.env.OPTOGRAM_PROXY_CATALOG_IDLE_MS ?? 5000))
const jobGuardMs = 15 * 60 * 1000

function resolveWorkerCommand() {
  if (process.env.OPTOGRAM_PROXY_WORKER_CMD) {
    const parsed = JSON.parse(process.env.OPTOGRAM_PROXY_WORKER_CMD)
    if (Array.isArray(parsed) && parsed.length > 0) {
      return { cmd: String(parsed[0]), args: parsed.slice(1).map(String) }
    }
  }
  const python = process.platform === "win32"
    ? path.join(root, "runtime", "venv", "Scripts", "python.exe")
    : path.join(root, "runtime", "venv", "bin", "python")
  return { cmd: python, args: ["-m", "optogram.mcp_server"] }
}

function workerCommandKey() {
  const { cmd, args } = resolveWorkerCommand()
  return `${cmd}\0${args.join("\0")}`
}

function readStateStamp() {
  try {
    const st = statSync(stateFile)
    return `${st.mtimeMs}:${st.size}`
  } catch {
    return "none"
  }
}

function readCatalogCache(expectedStamp) {
  if (expectedStamp === "none") return null
  try {
    const raw = JSON.parse(readFileSync(cacheFile, "utf8"))
    if (
      raw
      && raw.stamp === expectedStamp
      && raw.workerKey === workerCommandKey()
      && raw.initResult
      && raw.toolsResult
    ) {
      return raw
    }
  } catch {
    // cache miss or unreadable
  }
  return null
}

function writeCatalogCache(stamp, initResult, toolsResult) {
  if (!stamp || stamp === "none" || !initResult || !toolsResult) return
  try {
    mkdirSync(path.dirname(cacheFile), { recursive: true })
    const tmp = `${cacheFile}.${process.pid}.tmp`
    writeFileSync(
      tmp,
      JSON.stringify({
        stamp,
        workerKey: workerCommandKey(),
        initResult,
        toolsResult,
      }),
    )
    renameSync(tmp, cacheFile)
  } catch {
    // best-effort cache write
  }
}

function writeHost(obj) {
  process.stdout.write(`${JSON.stringify(obj)}\n`)
}

let worker = null
let workerStamp = readStateStamp()
let workerReady = false
let savedInitialize = null
let initializedSeen = false
let shuttingDown = false
let lifecycleOp = null
let reinitSeq = 0

let lastActivityAt = Date.now()
let hasToolCallSinceSpawn = false
let jobGuardUntil = 0
let liveInitResult = null
let liveToolsResult = null

const inFlight = new Map() // idKey -> { method, toolName }
const pendingMessages = []

function killWorker(proc) {
  if (!proc || proc.exitCode !== null || proc.killed) return Promise.resolve()
  return new Promise((resolve) => {
    let settled = false
    const done = () => {
      if (settled) return
      settled = true
      resolve()
    }
    proc.once("exit", done)
    try {
      proc.stdin?.end()
    } catch {
      // ignore
    }
    const termTimer = setTimeout(() => {
      try {
        proc.kill("SIGTERM")
      } catch {
        // ignore
      }
    }, 1000)
    termTimer.unref?.()
    const killTimer = setTimeout(() => {
      try {
        proc.kill("SIGKILL")
      } catch {
        // ignore
      }
      done()
    }, 2500)
    killTimer.unref?.()
  })
}

function spawnWorker({ replayInit = false } = {}) {
  const { cmd, args } = resolveWorkerCommand()
  const stamp = readStateStamp()
  const proc = spawn(cmd, args, {
    cwd: root,
    env: process.env,
    stdio: ["pipe", "pipe", "pipe"],
    windowsHide: true,
  })

  worker = proc
  workerStamp = stamp
  workerReady = !replayInit
  hasToolCallSinceSpawn = false
  lastActivityAt = Date.now()

  const internalInitId = replayInit && savedInitialize ? `__optogram_reinit_${++reinitSeq}__` : null
  let resolveReady
  let rejectReady
  const readyPromise = replayInit && internalInitId
    ? new Promise((res, rej) => {
        resolveReady = res
        rejectReady = rej
      })
    : Promise.resolve()

  const rl = readline.createInterface({ input: proc.stdout, crlfDelay: Infinity })
  rl.on("line", (line) => {
    const trimmed = line.trim()
    if (!trimmed) return
    let msg
    try {
      msg = JSON.parse(trimmed)
    } catch {
      return
    }
    if (internalInitId && msg.id === internalInitId) {
      if (msg.result) {
        liveInitResult = msg.result
      }
      if (initializedSeen) {
        try {
          proc.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" })}\n`)
        } catch {
          // ignore
        }
      }
      workerReady = true
      lastActivityAt = Date.now()
      resolveReady?.()
      flushPending()
      return
    }
    if (msg.id !== undefined && msg.method === undefined) {
      const idKey = String(msg.id)
      const meta = inFlight.get(idKey)
      inFlight.delete(idKey)
      lastActivityAt = Date.now()
      if (meta && msg.result) {
        if (meta.method === "initialize") {
          liveInitResult = msg.result
        } else if (meta.method === "tools/list") {
          liveToolsResult = msg.result
          writeCatalogCache(workerStamp, liveInitResult, liveToolsResult)
        } else if (meta.method === "tools/call" && meta.toolName === "optogram_status") {
          const st = msg.result?.structuredContent?.status ?? msg.result?.status
          if (st === "completed" || st === "failed" || st === "cancelled") {
            jobGuardUntil = 0
          }
        }
      }
    }
    writeHost(msg)
  })

  proc.stderr?.on("data", (chunk) => {
    process.stderr.write(chunk)
  })

  proc.on("error", (err) => {
    process.stderr.write(`[optogram-proxy] worker error: ${err.message}\n`)
    if (worker === proc) {
      worker = null
      workerReady = false
    }
    rejectReady?.(err)
  })

  proc.on("exit", (code, signal) => {
    if (worker === proc) {
      worker = null
      workerReady = false
    }
    if (rejectReady && !workerReady) {
      rejectReady(new Error(`worker exited during re-initialization (code=${code}, signal=${signal})`))
    }
    if (shuttingDown) return
    for (const idKey of Array.from(inFlight.keys())) {
      inFlight.delete(idKey)
      const numericId = Number(idKey)
      const id = Number.isFinite(numericId) && String(numericId) === idKey ? numericId : idKey
      writeHost({
        jsonrpc: "2.0",
        id,
        error: {
          code: -32000,
          message: "optogram worker restarted (e.g. during update); retry the tool call.",
        },
      })
    }
  })

  if (internalInitId && savedInitialize) {
    const initPayload = {
      jsonrpc: "2.0",
      id: internalInitId,
      method: "initialize",
      params: savedInitialize.params ?? {},
    }
    try {
      proc.stdin.write(`${JSON.stringify(initPayload)}\n`)
    } catch (err) {
      rejectReady?.(err)
    }
  }

  return readyPromise
}

function sendToWorker(msg) {
  if (!worker || !worker.stdin || worker.stdin.destroyed) return false
  if (msg.id !== undefined && msg.method !== undefined) {
    inFlight.set(String(msg.id), {
      method: msg.method,
      toolName: msg.method === "tools/call" ? String(msg.params?.name ?? "") : "",
    })
  }
  if (msg.method === "tools/call") {
    hasToolCallSinceSpawn = true
    if (msg.params?.name === "optogram_process") {
      jobGuardUntil = Date.now() + jobGuardMs
    }
  }
  lastActivityAt = Date.now()
  worker.stdin.write(`${JSON.stringify(msg)}\n`)
  return true
}

function flushPending() {
  if (!worker || !workerReady) return
  while (pendingMessages.length > 0) {
    const next = pendingMessages.shift()
    if (!sendToWorker(next)) {
      pendingMessages.unshift(next)
      break
    }
  }
}

async function sleepWorker() {
  if (shuttingDown || lifecycleOp || !worker || inFlight.size > 0) return
  lifecycleOp = (async () => {
    const old = worker
    worker = null
    workerReady = false
    hasToolCallSinceSpawn = false
    await killWorker(old)
  })()
    .catch(() => {})
    .finally(() => {
      lifecycleOp = null
    })
  return lifecycleOp
}

async function ensureWorkerReady({ forceRestart = false } = {}) {
  if (shuttingDown) return
  if (lifecycleOp) {
    await lifecycleOp
    if (worker && workerReady && !forceRestart && readStateStamp() === workerStamp) {
      flushPending()
      return
    }
  }
  const currentStamp = readStateStamp()
  const stampChanged = currentStamp !== workerStamp
  const needsSpawn = forceRestart || !worker || (stampChanged && inFlight.size === 0)
  if (!needsSpawn) {
    flushPending()
    return
  }

  lifecycleOp = (async () => {
    const old = worker
    worker = null
    workerReady = false
    if (old) {
      await killWorker(old)
    }
    if (shuttingDown) return
    await spawnWorker({ replayInit: Boolean(savedInitialize) })
    if (stampChanged) {
      writeHost({ jsonrpc: "2.0", method: "notifications/tools/list_changed" })
    }
    flushPending()
  })()
    .catch((err) => {
      process.stderr.write(`[optogram-proxy] worker wake/reload failed: ${err?.message ?? err}\n`)
    })
    .finally(() => {
      lifecycleOp = null
    })

  return lifecycleOp
}

const hostRl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity })
hostRl.on("line", async (line) => {
  const trimmed = line.trim()
  if (!trimmed) return
  let msg
  try {
    msg = JSON.parse(trimmed)
  } catch {
    return
  }

  if (msg.method === "initialize") {
    savedInitialize = msg
    const stamp = readStateStamp()
    const cached = !worker ? readCatalogCache(stamp) : null
    if (cached) {
      workerStamp = stamp
      liveInitResult = cached.initResult
      liveToolsResult = cached.toolsResult
      writeHost({ jsonrpc: "2.0", id: msg.id, result: cached.initResult })
      return
    }
    if (!worker) {
      spawnWorker({ replayInit: false })
    }
    sendToWorker(msg)
    return
  }

  if (msg.method === "notifications/initialized") {
    initializedSeen = true
    if (worker && workerReady) {
      sendToWorker(msg)
    }
    return
  }

  if (msg.method === "tools/list") {
    const stamp = readStateStamp()
    const cached = readCatalogCache(stamp)
    if (cached && (!worker || stamp === workerStamp)) {
      workerStamp = stamp
      liveInitResult = cached.initResult
      liveToolsResult = cached.toolsResult
      writeHost({ jsonrpc: "2.0", id: msg.id, result: cached.toolsResult })
      return
    }
  }

  if (msg.method === "tools/call") {
    hasToolCallSinceSpawn = true
    lastActivityAt = Date.now()
  }

  const stampChanged = readStateStamp() !== workerStamp
  if (!worker || (stampChanged && inFlight.size === 0 && savedInitialize)) {
    pendingMessages.push(msg)
    await ensureWorkerReady({ forceRestart: Boolean(worker && stampChanged) })
    return
  }

  if (lifecycleOp || !workerReady) {
    pendingMessages.push(msg)
    return
  }

  if (!sendToWorker(msg)) {
    pendingMessages.push(msg)
    await ensureWorkerReady({ forceRestart: true })
  }
})

// Background watcher:
// 1) On `install-state.json` change, sleep any idle worker and notify host (no 7-way eager respawn storm).
// 2) Put idle Python workers to sleep so unused workspaces hold 0 MB of Python/ONNX/Whisper RAM.
function runMaintenanceTick() {
  if (shuttingDown || lifecycleOp || inFlight.size > 0) return

  const currentStamp = readStateStamp()
  if (savedInitialize && currentStamp !== workerStamp) {
    workerStamp = currentStamp
    liveInitResult = null
    liveToolsResult = null
    const afterSleep = () => {
      if (!shuttingDown) {
        writeHost({ jsonrpc: "2.0", method: "notifications/tools/list_changed" })
      }
    }
    if (worker) {
      sleepWorker().then(afterSleep)
    } else {
      afterSleep()
    }
    return
  }

  if (!worker || Date.now() < jobGuardUntil) return
  const elapsed = Date.now() - lastActivityAt
  if (!hasToolCallSinceSpawn && catalogIdleMs > 0 && elapsed >= catalogIdleMs) {
    sleepWorker()
  } else if (hasToolCallSinceSpawn && idleMs > 0 && elapsed >= idleMs) {
    sleepWorker()
  }
}

let pollTimer = null
const startJitter = Math.floor(Math.random() * Math.min(pollMs, 1000))
const jitterTimer = setTimeout(() => {
  runMaintenanceTick()
  pollTimer = setInterval(runMaintenanceTick, pollMs)
  pollTimer.unref?.()
}, startJitter)
jitterTimer.unref?.()

async function shutdown() {
  if (shuttingDown) return
  shuttingDown = true
  clearTimeout(jitterTimer)
  if (pollTimer) clearInterval(pollTimer)
  await killWorker(worker)
  process.exit(0)
}

hostRl.on("close", shutdown)
process.on("SIGINT", shutdown)
process.on("SIGTERM", shutdown)
