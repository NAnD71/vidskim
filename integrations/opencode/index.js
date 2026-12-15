import { execFile } from "node:child_process"
import { statSync } from "node:fs"
import { readFile } from "node:fs/promises"
import path from "node:path"
import { promisify } from "node:util"

const execute = promisify(execFile)
const toolNames = /optogram_(open|read|plan|assess|finish|ask|search|process|status|cancel|jobs)$/
const jsRuntimePattern = /(?:^|[\\/])(node|bun)(?:\.exe)?$/i

function findExecutable(names, pathEnv) {
  const dirs = String(pathEnv ?? "").split(path.delimiter).filter(Boolean)
  for (const dir of dirs) {
    for (const name of names) {
      const candidate = path.join(dir, name)
      try {
        if (statSync(candidate).isFile()) return candidate
      } catch {
        // continue searching PATH
      }
    }
  }
  return null
}

function getPathEnv(env) {
  if (!env || typeof env !== "object") return ""
  for (const [key, value] of Object.entries(env)) {
    if (key.toLowerCase() === "path" && typeof value === "string" && value) {
      return value
    }
  }
  return ""
}

export function resolveMcpCommand(config, proxyScript, execPath = process.execPath) {
  if (jsRuntimePattern.test(String(execPath ?? ""))) {
    return [execPath, proxyScript]
  }
  const names = process.platform === "win32"
    ? ["node.exe", "bun.exe"]
    : ["node", "bun"]
  const runtime = findExecutable(names, getPathEnv(config.environment))
  if (runtime) {
    return [runtime, proxyScript]
  }
  return [config.python, "-m", "optogram.mcp_server"]
}

function configuration(options) {
  const root = path.resolve(String(options?.root ?? ""))
  if (!options?.root || !path.isAbsolute(root)) {
    throw new Error("optogram requires an absolute options.root")
  }
  const python = process.platform === "win32"
    ? path.join(root, "runtime", "venv", "Scripts", "python.exe")
    : path.join(root, "runtime", "venv", "bin", "python")
  const inherited = Object.fromEntries(
    Object.entries(process.env).filter(([, value]) => typeof value === "string"),
  )
  const existingPath = getPathEnv(inherited)
  for (const key of Object.keys(inherited)) {
    if (key.toLowerCase() === "path" && key !== "PATH") {
      delete inherited[key]
    }
  }
  const environment = {
    ...inherited,
    OPTOGRAM_HOME: root,
    PYTHONUTF8: "1",
    PYTHONIOENCODING: "utf-8",
    PYTHONPYCACHEPREFIX: path.join(root, "cache", "pyc"),
    PIP_CACHE_DIR: path.join(root, "cache", "pip"),
    UV_CACHE_DIR: path.join(root, "cache", "uv"),
    TEMP: path.join(root, "cache", "temp"),
    TMP: path.join(root, "cache", "temp"),
    TMPDIR: path.join(root, "cache", "temp"),
    HF_HOME: path.join(root, "cache", "models", "hf"),
    HF_HUB_CACHE: path.join(root, "cache", "models", "hf", "hub"),
    HUGGINGFACE_HUB_CACHE: path.join(root, "cache", "models", "hf", "hub"),
    XDG_CACHE_HOME: path.join(root, "cache", "xdg"),
    TORCH_HOME: path.join(root, "cache", "models", "torch"),
  }
  environment.PATH = `${path.join(root, "bin")}${path.delimiter}${existingPath}`
  return { root, python, environment }
}

async function manage(config, arguments_) {
  await execute(config.python, ["-m", "optogram.cli", ...arguments_], {
    cwd: config.root,
    env: config.environment,
    windowsHide: true,
    timeout: 300000,
    maxBuffer: 1024 * 1024,
  })
}

export async function reconcileEvent(event, config, run = manage) {
  if (event.type === "session.deleted") {
    await run(config, ["session", "delete", event.data.sessionID, "--yes"])
  } else if (event.type === "session.forked") {
    await run(config, [
      "session",
      "fork",
      event.data.parentID,
      event.data.sessionID,
    ])
  }
}

export default {
  id: "optogram",
  async setup(ctx) {
    const config = configuration(ctx.options)
    await ctx.mcp.transform((editor) => {
      const proxyScript = path.join(config.root, "app", "integrations", "opencode", "mcp-proxy.mjs")
      editor.set("optogram", {
        type: "local",
        command: resolveMcpCommand(config, proxyScript),
        cwd: config.root,
        environment: config.environment,
        pool: true,
        timeout: { startup: 60000, catalog: 60000, execution: 3600000 },
        disabled: false,
      })
    })

    await ctx.tool.hook("execute.before", (event) => {
      if (!toolNames.test(String(event?.tool ?? ""))) return
      if (!event.input || typeof event.input !== "object" || Array.isArray(event.input)) return
      const sessionID = event.sessionID ?? event.context?.sessionID
      if (sessionID) event.input.session_id = sessionID
    })

    try {
      const skillPath = path.join(config.root, "app", "skills", "optogram", "SKILL.md")
      const content = await readFile(skillPath, "utf8")
      await ctx.skill.transform((editor) => {
        editor.add({
          id: "optogram",
          name: "optogram",
          description: "Search Bilibili and YouTube videos and read timestamped evidence with session-scoped cleanup.",
          path: skillPath,
          content,
        })
      })
    } catch (error) {
      console.error("optogram skill registration failed", error)
    }

    const controller = new AbortController()
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({
          types: ["session.deleted", "session.forked"],
          signal: controller.signal,
        })) {
          try {
            await reconcileEvent(event, config)
          } catch (error) {
            console.error(`optogram ${event.type} cache reconciliation failed`, error)
          }
        }
      } catch (error) {
        if (!controller.signal.aborted) console.error("optogram event subscription failed", error)
      }
    })()
    return () => controller.abort()
  },
}
