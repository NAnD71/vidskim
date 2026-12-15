[CmdletBinding()]
param(
    [switch]$Yes
)

$ErrorActionPreference = "Stop"
$Root = [IO.Path]::GetFullPath((Split-Path -Parent $MyInvocation.MyCommand.Path))
$statePath = Join-Path $Root "install-state.json"
if (-not (Test-Path $statePath)) {
    throw "This directory is not a optogram portable installation: $Root"
}
if (-not $Yes) {
    $answer = Read-Host "Delete optogram, all sessions, credentials, models and caches under '$Root'? Type DELETE to continue"
    if ($answer -ne "DELETE") {
        Write-Output "Uninstall cancelled"
        return
    }
}
$state = Get-Content -Raw $statePath | ConvertFrom-Json
$launcher = Join-Path $Root "optogram.cmd"
if ((Test-Path $launcher) -and $state.harnessConfigs) {
    try {
        $env:OPTOGRAM_REAL_HOME = $env:USERPROFILE
        & $launcher setup --remove | Out-Null
    } catch {
        Write-Warning "Could not run 'optogram setup --remove'; falling back to direct config cleanup."
    }
}
$pluginPath = Join-Path $Root "app\integrations\opencode"
foreach ($configPath in @($state.openCodeConfigs)) {
    if (-not $configPath -or -not (Test-Path $configPath)) { continue }
    try {
        $config = Get-Content -Raw $configPath | ConvertFrom-Json
        if ($config.PSObject.Properties.Name -contains "plugins") {
            $config.plugins = @($config.plugins | Where-Object {
                $_.options.root -ne $Root -and $_.package -ne $pluginPath
            })
            $config | ConvertTo-Json -Depth 30 | Set-Content -Path $configPath -Encoding utf8
        }
    } catch {
        Write-Warning "Could not edit '$configPath'. Remove the optogram plugin entry manually: $($_.Exception.Message)"
    }
}

# Stop processes whose executable lives in this root, plus any mcp-proxy.mjs holding this root.
$proxyMarker = Join-Path $Root "app\integrations\opencode\mcp-proxy.mjs"
$owned = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($Root, [StringComparison]::OrdinalIgnoreCase)) -or
    ($_.CommandLine -and $_.CommandLine.IndexOf($proxyMarker, [StringComparison]::OrdinalIgnoreCase) -ge 0)
}
foreach ($process in $owned) {
    Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Milliseconds 300
Set-Location (Split-Path -Parent $Root)
$lastError = $null
for ($attempt = 0; $attempt -lt 6; $attempt++) {
    try {
        Remove-Item -LiteralPath $Root -Recurse -Force -ErrorAction Stop
        break
    } catch {
        $lastError = $_
        Start-Sleep -Milliseconds (500 * ($attempt + 1))
    }
}
if (Test-Path $Root) {
    throw "Some files remain locked under $Root. Close processes using that directory and retry. $lastError"
}
Write-Output "optogram and all portable data were removed from $Root"
