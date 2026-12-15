#!/usr/bin/env node
/**
 * Zero-dependency CLI wrapper for portable optogram.
 *
 * Keeps Python, FFmpeg, yt-dlp, models, and caches inside a single portable
 * directory while giving users and AI agents one clean global `optogram`
 * command across Windows, macOS, and Linux.
 */

import { spawnSync } from "node:child_process"
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import os from "node:os"
import path from "node:path"

const DEFAULT_REPO = "NAnD71/optogram"

function pointerFilePath() {
  const override = process.env.OPTOGRAM_CONFIG_DIR
  const base = override
    ? path.resolve(override)
    : path.join(os.homedir(), ".config", "optogram")
  return path.join(base, "root.json")
}

function readSavedRoot(file = pointerFilePath()) {
  try {
    const raw = readFileSync(file, "utf8")
    const parsed = JSON.parse(raw)
    if (parsed && typeof parsed.root === "string" && parsed.root.trim()) {
      return path.resolve(parsed.root.trim())
    }
  } catch {
    // ignore missing or malformed pointer
  }
  return null
}

function saveRootPointer(root) {
  const file = pointerFilePath()
  mkdirSync(path.dirname(file), { recursive: true })
  writeFileSync(
    file,
    `${JSON.stringify({ root: path.resolve(root), updatedAt: new Date().toISOString() }, null, 2)}\n`,
    "utf8",
  )
}

function clearRootPointer(targetRoot) {
  const file = pointerFilePath()
  if (!existsSync(file)) return
  try {
    const current = readSavedRoot()
    if (!current || path.resolve(current).toLowerCase() === path.resolve(targetRoot).toLowerCase()) {
      rmSync(file, { force: true })
    }
  } catch {
    // ignore
  }
}

function defaultPortableRoot() {
  if (process.platform === "win32") {
    for (const drive of ["D", "E", "F", "G"]) {
      if (existsSync(`${drive}:\\`)) {
        return `${drive}:\\optogram`
      }
    }
    return path.join(os.homedir(), "optogram")
  }
  return path.join(os.homedir(), ".local", "share", "optogram")
}

function extractFlagValue(argv, names) {
  for (let i = 0; i < argv.length; i++) {
    const token = argv[i]
    for (const name of names) {
      if (token === name && i + 1 < argv.length) {
        return argv[i + 1]
      }
      if (token.startsWith(`${name}=`)) {
        return token.slice(name.length + 1)
      }
    }
  }
  return null
}

function resolveRoot(argv) {
  const fromFlag = extractFlagValue(argv, ["--root", "-Root"])
  if (fromFlag) return path.resolve(fromFlag)
  if (process.env.OPTOGRAM_HOME) return path.resolve(process.env.OPTOGRAM_HOME)
  if (process.env.OPTOGRAM_ROOT) return path.resolve(process.env.OPTOGRAM_ROOT)
  const saved = readSavedRoot()
  if (saved) return saved
  if (!process.env.OPTOGRAM_CONFIG_DIR) {
    const legacyConfig = process.env.VIDSKIM_CONFIG_DIR || path.join(os.homedir(), ".config", "vidskim")
    const legacyRoot = readSavedRoot(path.join(legacyConfig, "root.json"))
    if (legacyRoot && existsSync(path.join(legacyRoot, "install-state.json"))) return legacyRoot
  }
  return defaultPortableRoot()
}

function launcherForRoot(root) {
  return process.platform === "win32"
    ? path.join(root, "optogram.cmd")
    : path.join(root, "optogram")
}

function isInteractiveTty() {
  return Boolean(process.stdin.isTTY && process.stdout.isTTY)
}

function printWrapperHelp(root) {
  const installed = existsSync(launcherForRoot(root))
  const status = installed ? `installed at ${root}` : `not installed yet (default target: ${root})`
  process.stdout.write(
    [
      "optogram — Portable Bilibili and YouTube search & video evidence MCP/CLI",
      `Status: ${status}`,
      "",
      "Core commands:",
      "  optogram install      Install portable runtime & configure AI harnesses (TUI or --yes)",
      "  optogram setup        Configure / reconfigure AI harnesses & Whisper model",
      "  optogram update       Update in place while preserving configuration",
      "  optogram doctor       Check & repair portable runtime, FFmpeg, yt-dlp, endpoints",
      "  optogram login        Official Bilibili QR login (read-only cookie in OS keychain)",
      "  optogram uninstall    Remove harness configs, credentials & portable directory",
      "",
      "Install options:",
      "  --root PATH             Portable installation directory",
      "  --whisper MODEL         small (default) | large-v3 | none",
      "  -a, --agent NAME        Target harness(es), e.g. opencode,claude,cursor,pi",
      "  -y, --yes               Non-interactive install (auto-enabled when no TTY)",
      "  --version TAG           Install a specific GitHub release tag (e.g. v0.2.0)",
      "  --dry-run               Print install plan without writing files",
      "",
    ].join("\n"),
  )
}

function parseInstallArgs(args) {
  const opts = {
    root: null,
    whisper: null,
    profile: null,
    agents: [],
    yes: false,
    repo: process.env.OPTOGRAM_REPO || null,
    version: process.env.OPTOGRAM_VERSION || null,
    rebuildRuntime: false,
    skipDoctor: false,
    dryRun: false,
  }
  for (let i = 0; i < args.length; i++) {
    const a = args[i]
    const next = () => (i + 1 < args.length ? args[++i] : "")
    if (a === "--root") opts.root = next()
    else if (a.startsWith("--root=")) opts.root = a.slice(7)
    else if (a === "--whisper" || a === "--whisper-model") opts.whisper = next()
    else if (a.startsWith("--whisper=")) opts.whisper = a.slice(10)
    else if (a.startsWith("--whisper-model=")) opts.whisper = a.slice(16)
    else if (a === "--profile") opts.profile = next()
    else if (a.startsWith("--profile=")) opts.profile = a.slice(10)
    else if (a === "-a" || a === "--agent") opts.agents.push(next())
    else if (a.startsWith("--agent=")) opts.agents.push(a.slice(8))
    else if (a === "-y" || a === "--yes") opts.yes = true
    else if (a === "--repo") opts.repo = next()
    else if (a.startsWith("--repo=")) opts.repo = a.slice(7)
    else if (a === "--version") opts.version = next()
    else if (a.startsWith("--version=")) opts.version = a.slice(10)
    else if (a === "--rebuild-runtime") opts.rebuildRuntime = true
    else if (a === "--skip-doctor") opts.skipDoctor = true
    else if (a === "--dry-run" || a === "--preview") opts.dryRun = true
    else if (a === "-h" || a === "--help") return { help: true }
    else throw new Error(`Unknown install option: ${a}`)
  }

  if (!opts.profile && opts.whisper === "none") opts.profile = "core"
  else if (!opts.profile && (opts.whisper === "small" || opts.whisper === "large-v3")) opts.profile = "full"

  // Auto-enable non-interactive mode when invoked by an AI agent without a TTY.
  if (!opts.yes && !isInteractiveTty() && opts.agents.length === 0) {
    opts.yes = true
  }
  return opts
}

async function downloadInstaller(repo, version) {
  const ext = process.platform === "win32" ? "ps1" : "sh"
  const scriptName = `install.${ext}`
  const urls = version
    ? [
        `https://github.com/${repo}/releases/download/${version}/${scriptName}`,
        `https://raw.githubusercontent.com/${repo}/${version}/scripts/${scriptName}`,
      ]
    : [
        `https://github.com/${repo}/releases/latest/download/${scriptName}`,
        `https://raw.githubusercontent.com/${repo}/main/scripts/${scriptName}`,
      ]

  let lastErr = null
  for (const url of urls) {
    try {
      const resp = await fetch(url, {
        headers: { "User-Agent": "optogram-npm-cli" },
        redirect: "follow",
      })
      if (!resp.ok) {
        lastErr = new Error(`HTTP ${resp.status} for ${url}`)
        continue
      }
      const text = await resp.text()
      const dest = path.join(os.tmpdir(), `optogram-${scriptName}`)
      writeFileSync(dest, text, "utf8")
      return dest
    } catch (err) {
      lastErr = err
    }
  }
  throw new Error(`Failed to download ${scriptName} from GitHub (${repo}): ${lastErr?.message ?? lastErr}`)
}

function findPowerShell() {
  for (const candidate of ["pwsh", "powershell"]) {
    const check = spawnSync(candidate, ["-NoProfile", "-Command", "exit 0"], { stdio: "ignore" })
    if (check.status === 0) return candidate
  }
  throw new Error("Neither pwsh nor powershell was found on PATH.")
}

async function runInstall(subArgs) {
  const opts = parseInstallArgs(subArgs)
  if (opts.help) {
    printWrapperHelp(resolveRoot(subArgs))
    return 0
  }

  const root = opts.root ? path.resolve(opts.root) : resolveRoot(subArgs)
  const repo = opts.repo || DEFAULT_REPO

  if (opts.dryRun) {
    const plan = {
      dry_run: true,
      root,
      profile: opts.profile || "full",
      whisper: opts.whisper || (opts.profile === "core" ? "none" : "small"),
      agents: opts.agents,
      yes: opts.yes,
      interactive_tty: isInteractiveTty(),
      source: { type: "github", repo, version: opts.version || "latest" },
      pointer_file: pointerFilePath(),
    }
    process.stdout.write(`${JSON.stringify(plan, null, 2)}\n`)
    return 0
  }

  const installerPath = await downloadInstaller(repo, opts.version)
  const env = { ...process.env, OPTOGRAM_REPO: repo }
  if (opts.version) env.OPTOGRAM_VERSION = opts.version

  let result
  if (process.platform === "win32") {
    const ps = findPowerShell()
    const psArgs = ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", installerPath, "-Root", root, "-Repo", repo]
    if (opts.profile) psArgs.push("-Profile", opts.profile)
    if (opts.whisper) psArgs.push("-WhisperModel", opts.whisper)
    if (opts.agents.length > 0) psArgs.push("-Agent", opts.agents.join(","))
    if (opts.yes) psArgs.push("-Yes")
    if (opts.version) psArgs.push("-Version", opts.version)
    if (opts.rebuildRuntime) psArgs.push("-RebuildRuntime")
    if (opts.skipDoctor) psArgs.push("-SkipDoctor")
    result = spawnSync(ps, psArgs, { stdio: "inherit", env })
  } else {
    const shArgs = [installerPath, "--root", root, "--repo", repo]
    if (opts.profile) shArgs.push("--profile", opts.profile)
    if (opts.whisper) shArgs.push("--whisper-model", opts.whisper)
    for (const a of opts.agents) shArgs.push("--agent", a)
    if (opts.yes) shArgs.push("--yes")
    if (opts.version) shArgs.push("--version", opts.version)
    if (opts.rebuildRuntime) shArgs.push("--rebuild-runtime")
    if (opts.skipDoctor) shArgs.push("--skip-doctor")
    result = spawnSync("bash", shArgs, { stdio: "inherit", env })
  }

  try {
    rmSync(installerPath, { force: true })
  } catch {
    // ignore temp cleanup errors
  }

  if (result.status === 0) {
    saveRootPointer(root)
  }
  return result.status ?? 1
}

function stripRootFlag(argv) {
  const out = []
  for (let i = 0; i < argv.length; i++) {
    const token = argv[i]
    if (token === "--root" || token === "-Root") {
      i++
      continue
    }
    if (token.startsWith("--root=") || token.startsWith("-Root=")) {
      continue
    }
    out.push(token)
  }
  return out
}

function forwardToPortable(root, argv) {
  const launcher = launcherForRoot(root)
  if (!existsSync(launcher)) {
    process.stderr.write(
      `optogram is not installed at ${root}.\n` +
        "Run 'optogram install' (or 'npx -y optogram install --yes' in non-interactive shells) first.\n",
    )
    return 1
  }

  const cleanArgv = stripRootFlag(argv)
  const cmd = cleanArgv[0]
  if (cmd === "serve" || cmd === "mcp") {
    const proxyScript = path.join(root, "app", "integrations", "opencode", "mcp-proxy.mjs")
    if (existsSync(proxyScript)) {
      const res = spawnSync(process.execPath, [proxyScript], {
        stdio: "inherit",
        cwd: root,
        env: { ...process.env, OPTOGRAM_HOME: root },
      })
      return res.status ?? 0
    }
  }

  let res
  if (process.platform === "win32") {
    res = spawnSync("cmd.exe", ["/d", "/s", "/c", launcher, ...cleanArgv], {
      stdio: "inherit",
      env: { ...process.env, OPTOGRAM_HOME: root },
    })
  } else {
    res = spawnSync(launcher, cleanArgv, {
      stdio: "inherit",
      env: { ...process.env, OPTOGRAM_HOME: root },
    })
  }

  if (cmd === "uninstall" && res.status === 0 && !existsSync(launcher)) {
    clearRootPointer(root)
  }
  return res.status ?? 1
}

async function main() {
  const argv = process.argv.slice(2)
  const root = resolveRoot(argv)

  if (argv.length === 0) {
    if (existsSync(launcherForRoot(root))) {
      process.exit(forwardToPortable(root, ["--help"]))
    }
    printWrapperHelp(root)
    process.exit(0)
  }

  if (argv[0] === "-h" || argv[0] === "--help") {
    if (existsSync(launcherForRoot(root))) {
      process.exit(forwardToPortable(root, ["--help"]))
    }
    printWrapperHelp(root)
    process.exit(0)
  }

  if (argv[0] === "install") {
    try {
      const code = await runInstall(argv.slice(1))
      process.exit(code)
    } catch (err) {
      process.stderr.write(`optogram install failed: ${err?.message ?? err}\n`)
      process.exit(1)
    }
  }

  process.exit(forwardToPortable(root, argv))
}

main()
