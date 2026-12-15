[CmdletBinding()]
param(
    [string]$Root = "D:\optogram-smoke",
    [string]$Project = "D:\optogram-opencode-smoke"
)
$ErrorActionPreference = "Stop"
$source = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$cRejected = $false
try {
    & "$source\scripts\install.ps1" -Root "C:\Windows\optogram-forbidden" -DryRun 2>$null
} catch {
    $cRejected = $true
}
if (-not $cRejected) { throw "Installer did not reject C:" }
foreach ($path in @($Root, $Project)) {
    if (Test-Path $path) { throw "Smoke path already exists: $path" }
}
New-Item -ItemType Directory -Path $Project -Force | Out-Null
try {
    & "$source\scripts\install.ps1" -Root $Root -Profile core -OpenCodeProject $Project -SkipDoctor -KeepInstallCache
    if ($LASTEXITCODE -ne 0) { throw "Installer failed" }
    & "$source\scripts\install.ps1" -Root $Root -Profile core -OpenCodeProject $Project -SkipDoctor -KeepInstallCache
    if ($LASTEXITCODE -ne 0) { throw "Idempotent upgrade failed" }
    foreach ($path in @(
        "$Root\runtime\venv\Scripts\python.exe",
        "$Root\runtime\venv\Scripts\optogram.exe",
        "$Root\optogram.cmd",
        "$Root\uninstall.ps1",
        "$Project\opencode.json"
    )) {
        if (-not (Test-Path $path)) { throw "Missing installed file: $path" }
    }
    & "$Root\optogram.cmd" paths
    if ($LASTEXITCODE -ne 0) { throw "paths command failed" }
    & "$Root\optogram.cmd" cache status
    if ($LASTEXITCODE -ne 0) { throw "cache status failed" }
    & "$Root\optogram.cmd" session fork default child
    & "$Root\optogram.cmd" session delete child --yes
    $env:OPTOGRAM_HOME = $Root
    & "$Root\runtime\venv\Scripts\python.exe" -c "from optogram.mcp_server import mcp; assert mcp.name == 'optogram'"
    if ($LASTEXITCODE -ne 0) { throw "MCP import failed" }
    $config = Get-Content -Raw "$Project\opencode.json" | ConvertFrom-Json
    if (@($config.plugins).Count -ne 1) { throw "OpenCode registration missing" }
    & "$Root\uninstall.ps1" -Yes
    if (Test-Path $Root) { throw "Portable root survived uninstall" }
    $remaining = (Get-Content -Raw "$Project\opencode.json" | ConvertFrom-Json).plugins
    if (@($remaining).Count -ne 0) { throw "OpenCode plugin entry survived uninstall" }
    Write-Output "PORTABLE_SMOKE_OK"
} finally {
    if (Test-Path $Root) { Remove-Item -Recurse -Force $Root -ErrorAction SilentlyContinue }
    if (Test-Path $Project) { Remove-Item -Recurse -Force $Project -ErrorAction SilentlyContinue }
}
