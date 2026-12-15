import assert from "node:assert/strict"
import { spawn } from "node:child_process"
import { mkdir, rm, writeFile } from "node:fs/promises"
import path from "node:path"
import readline from "node:readline"
import test from "node:test"

import plugin, { reconcileEvent, resolveMcpCommand } from "../../integrations/opencode/index.js"

const root = path.resolve(".plugin-test-root")

test("OpenCode plugin registers MCP and injects only optogram session IDs", async () => {
  await rm(root, { recursive: true, force: true })
  const skillDirectory = path.join(root, "app", "skills", "optogram")
  await mkdir(skillDirectory, { recursive: true })
  await writeFile(path.join(skillDirectory, "SKILL.md"), "# test skill")
  let mcp
  let before
  let skill
  const ctx = {
    options: { root },
    mcp: { transform: async (callback) => callback({ set: (_name, value) => { mcp = value } }) },
    tool: { hook: async (name, callback) => { assert.equal(name, "execute.before"); before = callback } },
    skill: { transform: async (callback) => callback({ add: (value) => { skill = value } }) },
    event: {
      subscribe: async function* () {
        await new Promise(() => {})
      },
    },
  }
  const dispose = await plugin.setup(ctx)
  assert.equal(mcp.type, "local")
  assert.equal(mcp.environment.OPTOGRAM_HOME, root)
  assert.equal(mcp.command[0], process.execPath)
  assert.equal(mcp.command[1], path.join(root, "app", "integrations", "opencode", "mcp-proxy.mjs"))
  assert.ok(mcp.environment.PATH.startsWith(`${path.join(root, "bin")}${path.delimiter}`))
  assert.equal(mcp.environment.TMPDIR, path.join(root, "cache", "temp"))
  assert.equal(skill.id, "optogram")

  const input = { source: "BV1234567890" }
  before({ tool: "optogram_optogram_open", input, sessionID: "ses_123" })
  assert.equal(input.session_id, "ses_123")
  const unrelated = {}
  before({ tool: "read", input: unrelated, sessionID: "ses_123" })
  assert.equal(unrelated.session_id, undefined)
  const processInput = { video_ids: ["BV1234567890"] }
  before({ tool: "optogram_optogram_process", input: processInput, sessionID: "ses_123" })
  assert.equal(processInput.session_id, "ses_123")
  const planInput = { video_id: "BV1234567890_p1" }
  before({ tool: "optogram_optogram_plan", input: planInput, sessionID: "ses_123" })
  assert.equal(planInput.session_id, "ses_123")
  const attemptedCrossSession = { session_id: "explicit-other-session" }
  before({ tool: "optogram_read", input: attemptedCrossSession, sessionID: "ses_123" })
  assert.equal(attemptedCrossSession.session_id, "ses_123")
  dispose()
  await rm(root, { recursive: true, force: true })
})

test("lifecycle events map to exact delete and fork management calls", async () => {
  const calls = []
  const run = async (_config, arguments_) => calls.push(arguments_)
  await reconcileEvent(
    { type: "session.deleted", data: { sessionID: "ses_deleted" } },
    {},
    run,
  )
  await reconcileEvent(
    {
      type: "session.forked",
      data: { parentID: "ses_parent", sessionID: "ses_child" },
    },
    {},
    run,
  )
  assert.deepEqual(calls, [
    ["session", "delete", "ses_deleted", "--yes"],
    ["session", "fork", "ses_parent", "ses_child"],
  ])
})

test("resolveMcpCommand avoids compiled host execPath and falls back to portable python", () => {
  const fakeConfig = {
    python: path.join(root, "runtime", "venv", "Scripts", "python.exe"),
    environment: { PATH: "" },
  }
  const proxyScript = path.join(root, "app", "integrations", "opencode", "mcp-proxy.mjs")
  const compiledHost = process.platform === "win32"
    ? "C:\\Program Files\\OpenCode\\opencode.exe"
    : "/usr/local/bin/opencode"

  // Without node/bun on PATH, falls back directly to portable Python MCP server
  assert.deepEqual(
    resolveMcpCommand(fakeConfig, proxyScript, compiledHost),
    [fakeConfig.python, "-m", "optogram.mcp_server"],
  )

  // With node on PATH (including Windows mixed-case `Path`), uses node + hot-reload proxy
  for (const envObj of [
    { PATH: path.dirname(process.execPath) },
    { Path: path.dirname(process.execPath) },
  ]) {
    const withNode = { ...fakeConfig, environment: envObj }
    const resolved = resolveMcpCommand(withNode, proxyScript, compiledHost)
    assert.equal(resolved[1], proxyScript)
    assert.match(path.basename(resolved[0]), /^(node|bun)(\.exe)?$/i)
  }
})

test("mcp-proxy hot-reloads worker when install-state.json changes without dropping host stdio", async () => {
  const proxyRoot = path.resolve(".proxy-test-root")
  await rm(proxyRoot, { recursive: true, force: true })
  await mkdir(proxyRoot, { recursive: true })
  const statePath = path.join(proxyRoot, "install-state.json")
  await writeFile(statePath, JSON.stringify({ version: 2, updatedAt: "v1" }))

  const fakeWorker = path.join(proxyRoot, "fake-worker.mjs")
  await writeFile(
    fakeWorker,
    [
      'import readline from "node:readline"',
      'const rl = readline.createInterface({ input: process.stdin })',
      'rl.on("line", (line) => {',
      '  const msg = JSON.parse(line)',
      '  if (msg.method === "initialize") {',
      '    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: msg.id, result: { protocolVersion: "2024-11-05", capabilities: {} } }) + "\\n")',
      '  } else if (msg.method === "tools/call") {',
      '    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: msg.id, result: { pid: process.pid } }) + "\\n")',
      '  }',
      '})',
    ].join("\n"),
  )

  const proxyScript = path.resolve("integrations/opencode/mcp-proxy.mjs")
  const child = spawn(process.execPath, [proxyScript], {
    env: {
      ...process.env,
      OPTOGRAM_HOME: proxyRoot,
      OPTOGRAM_PROXY_POLL_MS: "60000",
      OPTOGRAM_PROXY_WORKER_CMD: JSON.stringify([process.execPath, fakeWorker]),
    },
    stdio: ["pipe", "pipe", "pipe"],
  })

  const messages = []
  const waiters = []
  const rl = readline.createInterface({ input: child.stdout })
  rl.on("line", (line) => {
    const parsed = JSON.parse(line)
    messages.push(parsed)
    for (let i = waiters.length - 1; i >= 0; i--) {
      if (waiters[i].pred(parsed)) {
        const { resolve } = waiters.splice(i, 1)[0]
        resolve(parsed)
      }
    }
  })

  const waitFor = (pred, timeoutMs = 8000) => {
    const hit = messages.find(pred)
    if (hit) return Promise.resolve(hit)
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("timeout waiting for proxy message")), timeoutMs)
      waiters.push({
        pred,
        resolve: (val) => {
          clearTimeout(timer)
          resolve(val)
        },
      })
    })
  }

  try {
    child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id: 1, method: "initialize", params: {} })}\n`)
    await waitFor((m) => m.id === 1)
    child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" })}\n`)

    child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id: 2, method: "tools/call", params: {} })}\n`)
    const res1 = await waitFor((m) => m.id === 2)
    const pid1 = res1.result.pid
    assert.ok(pid1 > 0)

    // Simulate `optogram update` writing a new install-state.json
    await new Promise((r) => setTimeout(r, 30))
    await writeFile(statePath, JSON.stringify({ version: 2, updatedAt: "v2-updated-longer" }))

    // Next tool call should seamlessly hot-reload the worker and emit tools/list_changed
    child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id: 3, method: "tools/call", params: {} })}\n`)
    const listChanged = await waitFor((m) => m.method === "notifications/tools/list_changed")
    const res2 = await waitFor((m) => m.id === 3)
    assert.equal(listChanged.method, "notifications/tools/list_changed")
    assert.notEqual(res2.result.pid, pid1)
  } finally {
    child.stdin.end()
    await new Promise((resolve) => {
      child.once("exit", resolve)
      setTimeout(() => {
        child.kill("SIGKILL")
        resolve()
      }, 2000)
    })
    await rm(proxyRoot, { recursive: true, force: true })
  }
})

test("mcp-proxy caches catalog on disk and sleeps idle workers until next tools/call", async () => {
  const proxyRoot = path.resolve(".proxy-idle-test-root")
  await rm(proxyRoot, { recursive: true, force: true })
  await mkdir(proxyRoot, { recursive: true })
  const statePath = path.join(proxyRoot, "install-state.json")
  await writeFile(statePath, JSON.stringify({ version: 2, updatedAt: "v1-idle" }))

  const spawnCounter = path.join(proxyRoot, "spawn-count.txt")
  const fakeWorker = path.join(proxyRoot, "fake-worker-idle.mjs")
  await writeFile(
    fakeWorker,
    [
      'import { appendFileSync } from "node:fs"',
      'import readline from "node:readline"',
      `appendFileSync(${JSON.stringify(spawnCounter)}, process.pid + "\\n")`,
      'const rl = readline.createInterface({ input: process.stdin })',
      'rl.on("line", (line) => {',
      '  const msg = JSON.parse(line)',
      '  if (msg.method === "initialize") {',
      '    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: msg.id, result: { protocolVersion: "2024-11-05", capabilities: {} } }) + "\\n")',
      '  } else if (msg.method === "tools/list") {',
      '    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: msg.id, result: { tools: [{ name: "optogram_jobs" }] } }) + "\\n")',
      '  } else if (msg.method === "tools/call") {',
      '    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: msg.id, result: { pid: process.pid } }) + "\\n")',
      '  }',
      '})',
    ].join("\n"),
  )

  const proxyScript = path.resolve("integrations/opencode/mcp-proxy.mjs")
  const startProxy = () => {
    const child = spawn(process.execPath, [proxyScript], {
      env: {
        ...process.env,
        OPTOGRAM_HOME: proxyRoot,
        OPTOGRAM_PROXY_POLL_MS: "200",
        OPTOGRAM_PROXY_IDLE_MS: "250",
        OPTOGRAM_PROXY_CATALOG_IDLE_MS: "250",
        OPTOGRAM_PROXY_WORKER_CMD: JSON.stringify([process.execPath, fakeWorker]),
      },
      stdio: ["pipe", "pipe", "pipe"],
    })
    const messages = []
    const waiters = []
    const rl = readline.createInterface({ input: child.stdout })
    rl.on("line", (line) => {
      const parsed = JSON.parse(line)
      messages.push(parsed)
      for (let i = waiters.length - 1; i >= 0; i--) {
        if (waiters[i].pred(parsed)) {
          const { resolve } = waiters.splice(i, 1)[0]
          resolve(parsed)
        }
      }
    })
    const waitFor = (pred, timeoutMs = 8000) => {
      const hit = messages.find(pred)
      if (hit) return Promise.resolve(hit)
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("timeout waiting for proxy message")), timeoutMs)
        waiters.push({
          pred,
          resolve: (val) => {
            clearTimeout(timer)
            resolve(val)
          },
        })
      })
    }
    const stop = async () => {
      child.stdin.end()
      await new Promise((resolve) => {
        child.once("exit", resolve)
        setTimeout(() => {
          child.kill("SIGKILL")
          resolve()
        }, 2000)
      })
    }
    return { child, waitFor, stop }
  }

  const p1 = startProxy()
  let p2 = null
  try {
    // Proxy 1: cold start populates disk catalog cache, then sleeps when idle
    p1.child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id: 1, method: "initialize", params: {} })}\n`)
    await p1.waitFor((m) => m.id === 1)
    p1.child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" })}\n`)
    p1.child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id: 2, method: "tools/list", params: {} })}\n`)
    const list1 = await p1.waitFor((m) => m.id === 2)
    assert.equal(list1.result.tools[0].name, "optogram_jobs")

    // Wait for idle sleep to shut down worker #1
    await new Promise((r) => setTimeout(r, 900))

    // Proxy 2: answers initialize + tools/list from disk cache with ZERO worker spawns
    p2 = startProxy()
    p2.child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id: 10, method: "initialize", params: {} })}\n`)
    await p2.waitFor((m) => m.id === 10)
    p2.child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id: 11, method: "tools/list", params: {} })}\n`)
    const list2 = await p2.waitFor((m) => m.id === 11)
    assert.equal(list2.result.tools[0].name, "optogram_jobs")

    const { readFileSync } = await import("node:fs")
    const spawnsBeforeCall = readFileSync(spawnCounter, "utf8").trim().split(/\r?\n/).filter(Boolean)
    assert.equal(spawnsBeforeCall.length, 1)

    // Calling a tool on sleeping proxy 1 transparently wakes a fresh worker
    p1.child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id: 3, method: "tools/call", params: { name: "optogram_jobs" } })}\n`)
    const callRes = await p1.waitFor((m) => m.id === 3)
    assert.ok(callRes.result.pid > 0)
    assert.notEqual(String(callRes.result.pid), spawnsBeforeCall[0])
  } finally {
    await p1.stop()
    if (p2) await p2.stop()
    await rm(proxyRoot, { recursive: true, force: true })
  }
})
