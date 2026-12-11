<#
.SYNOPSIS
  Windows convenience wrapper for the cross-platform Nox test sessions.
.EXAMPLE
  .\scripts\test.ps1
  .\scripts\test.ps1 -Suite unit
  .\scripts\test.ps1 -Suite smoke
#>
[CmdletBinding()]
param(
    [ValidateSet("all", "unit", "integration", "lint", "plugin", "smoke", "live")]
    [string]$Suite = "all"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) { $Python = "python" }

Push-Location $RepoRoot
try {
    $env:PYTHONUTF8 = "1"
    $arguments = switch ($Suite) {
        "all" { @("-s", "tests-3.12", "lint", "plugin", "installer-syntax") }
        "unit" { @("-s", "tests-3.12", "--", "tests/unit") }
        "integration" { @("-s", "tests-3.12", "--", "tests/integration") }
        "lint" { @("-s", "lint", "installer-syntax") }
        "plugin" { @("-s", "plugin") }
        "smoke" { @("-s", "smoke") }
        "live" { @("-s", "live") }
    }
    & $Python -m nox @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Nox suite failed: $Suite (exit code $LASTEXITCODE)"
    }
    Write-Host "All requested checks passed ($Suite)." -ForegroundColor Green
} finally {
    Pop-Location
}
