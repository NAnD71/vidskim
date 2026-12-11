#!/usr/bin/env node
/**
 * Zero-dependency stdio MCP supervisor proxy for vidskim.
 *
 * Keeps the host's stdio connection permanently alive across `vidskim update`
 * and runtime rebuilds by managing the Python `vidskim.mcp_server` worker
 * process and transparently hot-reloading it when `install-state.json` changes.
 */

import { spawn } from "node:child_process"
import { statSync } from "node:fs"
import path from "node:path"
import readline from "node:readline"

const root = path.resolve(process.env.VIDSKIM_HOME || process.cwd())
const stateFile = path.join(root, "install-state.json")
const pollMs = Math.max(500, Number(process.env.VIDSKIM_PROXY_POLL_MS || 3000))

function resolveWorkerCommand() {
  if (process.env.VIDSKIM_PROXY_WORKER_CMD) {
    const parsed = JSON.parse(process.env.VIDSKIM_PROXY_WORKER_CMD)
    if (Array.isArray(parsed) && parsed.length > 0) {
      return { cmd: String(parsed[0]), args: parsed.slice(1).map(String) }
    }
  }
  const python = process.platform === "win32"
    ? path.join(root, "runtime", "venv", "Scripts", "python.exe")
    : path.join(root, "runtime", "venv", "bin", "python")
  return { cmd: python, args: ["-m", "vidskim.mcp_server"] }
}

function readStateStamp() {
  try {
    const st = statSync(stateFile)
    return `${st.mtimeMs}:${st.size}`
  } catch {
    return "none"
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
let restarting = null
let reinitSeq = 0

const inFlight = new Set()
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
    try {
      proc.kill("SIGTERM")
    } catch {
      // ignore
    }
    const timer = setTimeout(() => {
      try {
        proc.kill("SIGKILL")
      } catch {
        // ignore
      }
      done()
    }, 2500)
    timer.unref?.()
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

  const internalInitId = replayInit && savedInitialize ? `__vidskim_reinit_${++reinitSeq}__` : null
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
      if (initializedSeen) {
        try {
          proc.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" })}\n`)
        } catch {
          // ignore
        }
      }
      workerReady = true
      resolveReady?.()
      writeHost({ jsonrpc: "2.0", method: "notifications/tools/list_changed" })
      flushPending()
      return
    }
    if (msg.id !== undefined && msg.method === undefined) {
      inFlight.delete(String(msg.id))
    }
    writeHost(msg)
  })

  proc.stderr?.on("data", (chunk) => {
    process.stderr.write(chunk)
  })

  proc.on("error", (err) => {
    process.stderr.write(`[vidskim-proxy] worker error: ${err.message}\n`)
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
    // Fail any in-flight requests cleanly instead of hanging or killing the host connection.
    for (const idKey of Array.from(inFlight)) {
      inFlight.delete(idKey)
      const numericId = Number(idKey)
      const id = Number.isFinite(numericId) && String(numericId) === idKey ? numericId : idKey
      writeHost({
        jsonrpc: "2.0",
        id,
        error: {
          code: -32000,
          message: "vidskim worker restarted (e.g. during update); retry the tool call.",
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
    inFlight.add(String(msg.id))
  }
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

async function restartWorkerIfNeeded({ force = false } = {}) {
  if (shuttingDown) return
  if (restarting) return restarting
  const currentStamp = readStateStamp()
  const needsRestart = force || !worker || (currentStamp !== workerStamp && inFlight.size === 0)
  if (!needsRestart) return

  restarting = (async () => {
    const old = worker
    worker = null
    workerReady = false
    if (old) {
      await killWorker(old)
    }
    if (shuttingDown) return
    await spawnWorker({ replayInit: Boolean(savedInitialize) })
    flushPending()
  })()
    .catch((err) => {
      process.stderr.write(`[vidskim-proxy] hot-reload failed: ${err?.message ?? err}\n`)
    })
    .finally(() => {
      restarting = null
    })

  return restarting
}

// Start the initial worker immediately so startup latency matches direct launch.
spawnWorker({ replayInit: false })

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
    if (!worker) {
      spawnWorker({ replayInit: false })
    }
    sendToWorker(msg)
    return
  }

  if (msg.method === "notifications/initialized") {
    initializedSeen = true
  }

  const stampChanged = readStateStamp() !== workerStamp
  if (!worker || (stampChanged && inFlight.size === 0 && savedInitialize)) {
    pendingMessages.push(msg)
    await restartWorkerIfNeeded({ force: !worker })
    return
  }

  if (restarting || !workerReady) {
    pendingMessages.push(msg)
    return
  }

  if (!sendToWorker(msg)) {
    pendingMessages.push(msg)
    await restartWorkerIfNeeded({ force: true })
  }
})

// Background idle watcher so updates apply seamlessly even before the next tool call.
const pollTimer = setInterval(() => {
  if (shuttingDown || restarting || !savedInitialize || inFlight.size > 0) return
  if (readStateStamp() !== workerStamp) {
    restartWorkerIfNeeded({ force: false })
  }
}, pollMs)
pollTimer.unref?.()

async function shutdown() {
  if (shuttingDown) return
  shuttingDown = true
  clearInterval(pollTimer)
  await killWorker(worker)
  process.exit(0)
}

hostRl.on("close", shutdown)
process.on("SIGINT", shutdown)
process.on("SIGTERM", shutdown)
