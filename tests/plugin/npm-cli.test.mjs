import assert from "node:assert/strict"
import { spawnSync } from "node:child_process"
import { existsSync } from "node:fs"
import { mkdir, rm, writeFile } from "node:fs/promises"
import path from "node:path"
import test from "node:test"

const cliBin = path.resolve("packages/cli/bin/vidskim.mjs")

function runCli(args, envExtra = {}) {
  return spawnSync(process.execPath, [cliBin, ...args], {
    encoding: "utf8",
    env: { ...process.env, ...envExtra },
  })
}

test("npm wrapper prints help when not installed and fails cleanly on unknown subcommand", async () => {
  const tmp = path.resolve(".npm-cli-test-1")
  await rm(tmp, { recursive: true, force: true })
  await mkdir(tmp, { recursive: true })
  const emptyRoot = path.join(tmp, "portable")
  const cfgDir = path.join(tmp, "cfg")
  try {
    const helpRes = runCli(["--help", "--root", emptyRoot], {
      VIDSKIM_CONFIG_DIR: cfgDir,
      VIDSKIM_HOME: "",
      VIDSKIM_ROOT: "",
    })
    assert.equal(helpRes.status, 0)
    assert.match(helpRes.stdout, /vidskim install/)
    assert.match(helpRes.stdout, /not installed yet/)

    const failRes = runCli(["version", "--root", emptyRoot], {
      VIDSKIM_CONFIG_DIR: cfgDir,
      VIDSKIM_HOME: "",
      VIDSKIM_ROOT: "",
    })
    assert.equal(failRes.status, 1)
    assert.match(failRes.stderr, /Run 'vidskim install'/)
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test("npm wrapper install --dry-run infers core profile from --whisper none and auto-enables --yes in non-TTY", async () => {
  const tmp = path.resolve(".npm-cli-test-2")
  await rm(tmp, { recursive: true, force: true })
  await mkdir(tmp, { recursive: true })
  const targetRoot = path.join(tmp, "portable")
  const cfgDir = path.join(tmp, "cfg")
  try {
    const res = runCli(
      ["install", "--root", targetRoot, "--whisper", "none", "--dry-run"],
      {
        VIDSKIM_CONFIG_DIR: cfgDir,
        VIDSKIM_HOME: "",
        VIDSKIM_ROOT: "",
      },
    )
    assert.equal(res.status, 0, res.stderr)
    const plan = JSON.parse(res.stdout)
    assert.equal(plan.dry_run, true)
    assert.equal(plan.root, targetRoot)
    assert.equal(plan.profile, "core")
    assert.equal(plan.whisper, "none")
    assert.equal(plan.yes, true)
    assert.equal(plan.source.type, "github")
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test("npm wrapper forwards commands via saved root.json pointer and clears pointer after uninstall", async () => {
  const tmp = path.resolve(".npm-cli-test-3")
  await rm(tmp, { recursive: true, force: true })
  const fakeRoot = path.join(tmp, "portable")
  const cfgDir = path.join(tmp, "cfg")
  await mkdir(fakeRoot, { recursive: true })
  await mkdir(cfgDir, { recursive: true })

  const pointerPath = path.join(cfgDir, "root.json")
  await writeFile(pointerPath, JSON.stringify({ root: fakeRoot }), "utf8")

  const isWin = process.platform === "win32"
  const launcher = path.join(fakeRoot, isWin ? "vidskim.cmd" : "vidskim")
  if (isWin) {
    await writeFile(
      launcher,
      [
        "@echo off",
        'if "%1"=="version" goto :ver',
        'if "%1"=="uninstall" goto :uninst',
        "echo FORWARDED:%*",
        "exit /b 0",
        ":ver",
        "echo 9.9.9",
        "exit /b 0",
        ":uninst",
        '(goto) 2>nul & del /f /q "%~f0" & exit /b 0',
      ].join("\r\n"),
      "ascii",
    )
  } else {
    await writeFile(
      launcher,
      [
        "#!/bin/sh",
        'if [ "$1" = "version" ]; then echo 9.9.9; exit 0; fi',
        'if [ "$1" = "uninstall" ]; then rm -f "$0"; exit 0; fi',
        'echo "FORWARDED:$*"',
      ].join("\n"),
      { encoding: "utf8", mode: 0o755 },
    )
  }

  try {
    const ver = runCli(["version"], {
      VIDSKIM_CONFIG_DIR: cfgDir,
      VIDSKIM_HOME: "",
      VIDSKIM_ROOT: "",
    })
    assert.equal(ver.status, 0, ver.stderr)
    assert.equal(ver.stdout.trim(), "9.9.9")

    const uninst = runCli(["uninstall", "--yes"], {
      VIDSKIM_CONFIG_DIR: cfgDir,
      VIDSKIM_HOME: "",
      VIDSKIM_ROOT: "",
    })
    assert.equal(uninst.status, 0, uninst.stderr)
    assert.equal(existsSync(pointerPath), false)
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})
