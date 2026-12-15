[CmdletBinding()]
param(
    [string]$Root = $env:OPTOGRAM_ROOT,
    [ValidateSet("", "core", "full")]
    [string]$Profile = "",
    [ValidateSet("", "small", "large-v3", "none")]
    [string]$WhisperModel = "",
    [string[]]$Agent,
    [switch]$Yes,
    [string]$Version = $env:OPTOGRAM_VERSION,
    [string]$Repo = "",
    [string]$OpenCodeProject,
    [switch]$Global,
    [switch]$Reconfigure,
    [switch]$SkipDoctor,
    [switch]$KeepInstallCache,
    [switch]$RebuildRuntime,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

if (-not $Agent -and $env:OPTOGRAM_AGENTS) {
    $Agent = @($env:OPTOGRAM_AGENTS -split ',' | Where-Object { $_.Trim() })
}
if (-not $Yes -and ($env:OPTOGRAM_YES -eq "1" -or $env:OPTOGRAM_YES -eq "true")) {
    $Yes = $true
}
$localSource = if ($PSScriptRoot) { Split-Path -Parent $PSScriptRoot } else { "" }
$remoteMode = -not ($localSource -and (Test-Path (Join-Path $localSource "pyproject.toml")) -and (Test-Path (Join-Path $localSource "src\cli.py")))
$sourceRoot = $localSource

function Assert-Sha256 {
    param(
        [string]$FilePath,
        [string]$ExpectedHash,
        [string]$Label
    )
    $expected = $ExpectedHash.Trim().ToLowerInvariant()
    if ($expected -notmatch '^[0-9a-f]{64}$') {
        throw "Invalid SHA-256 checksum for $Label"
    }
    $actual = (Get-FileHash -Path $FilePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $expected) {
        Remove-Item -Force -ErrorAction SilentlyContinue $FilePath
        throw "SHA-256 checksum mismatch for $Label (expected $expected, got $actual)"
    }
}

function Get-LocalGitMeta {
    param([string]$RepoDir)
    $meta = [ordered]@{ commit = $null; branch = $null; repo = $null }
    if (-not $RepoDir -or -not (Test-Path (Join-Path $RepoDir ".git"))) {
        return $meta
    }
    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if (-not $gitCmd) { return $meta }
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $commitLines = @(& $gitCmd.Source -C $RepoDir rev-parse --short HEAD 2>$null)
        if ($LASTEXITCODE -eq 0 -and $commitLines.Count -gt 0 -and $commitLines[0]) {
            $meta.commit = ([string]$commitLines[0]).Trim()
        }
        $branchLines = @(& $gitCmd.Source -C $RepoDir rev-parse --abbrev-ref HEAD 2>$null)
        if ($LASTEXITCODE -eq 0 -and $branchLines.Count -gt 0 -and $branchLines[0]) {
            $meta.branch = ([string]$branchLines[0]).Trim()
        }
        $remoteLines = @(& $gitCmd.Source -C $RepoDir remote get-url origin 2>$null)
        if ($LASTEXITCODE -eq 0 -and $remoteLines.Count -gt 0 -and $remoteLines[0]) {
            $remote = ([string]$remoteLines[0]).Trim()
            if ($remote -match 'github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$') {
                $meta.repo = $Matches[1]
            }
        }
    } finally {
        $ErrorActionPreference = $prevPref
    }
    return $meta
}

function Get-RemoteSource {
    param(
        [string]$DestDir,
        [string]$RepoSlug
    )
    if (Test-Path $DestDir) { Remove-Item -Recurse -Force $DestDir }
    New-Item -ItemType Directory -Path $DestDir -Force | Out-Null
    $archive = "$Root\cache\downloads\optogram-src.zip"
    $urls = if ($Version) {
        @(
            "https://github.com/$RepoSlug/releases/download/$Version/optogram-$Version.zip",
            "https://github.com/$RepoSlug/archive/refs/tags/$Version.zip"
        )
    } else {
        @(
            "https://github.com/$RepoSlug/releases/latest/download/optogram-src.zip",
            "https://github.com/$RepoSlug/archive/refs/heads/main.zip"
        )
    }
    $downloaded = $false
    $downloadedUri = ""
    foreach ($uri in $urls) {
        try {
            Write-Host "Downloading optogram source from $uri"
            Invoke-WebRequest -Uri $uri -OutFile $archive
            $downloaded = $true
            $downloadedUri = $uri
            break
        } catch {
            continue
        }
    }
    if (-not $downloaded) {
        throw "Failed to download optogram source archive from GitHub ($RepoSlug)"
    }
    if ($downloadedUri -match '/releases/(download/[^/]+|latest/download)/([^/]+)$') {
        $assetName = $Matches[2]
        $sumsUri = $downloadedUri.Substring(0, $downloadedUri.LastIndexOf('/') + 1) + "SHA256SUMS.txt"
        $sumsFile = "$Root\cache\downloads\SHA256SUMS.txt"
        try {
            Invoke-WebRequest -Uri $sumsUri -OutFile $sumsFile
            foreach ($line in (Get-Content -Path $sumsFile)) {
                $parts = $line.Trim() -split '\s+'
                if ($parts.Length -ge 2) {
                    $name = $parts[-1].TrimStart('*')
                    if ($name -eq $assetName) {
                        Assert-Sha256 -FilePath $archive -ExpectedHash $parts[0] -Label $assetName
                        break
                    }
                }
            }
        } catch {
            if ($_.Exception.Message -like "SHA-256 checksum mismatch*") { throw }
        }
    }
    Expand-Archive -Path $archive -DestinationPath $DestDir -Force
    $pyproject = Get-ChildItem -Path $DestDir -Filter "pyproject.toml" -Recurse -Depth 2 | Select-Object -First 1
    if (-not $pyproject) {
        throw "Downloaded archive does not contain pyproject.toml"
    }
    return $pyproject.Directory.FullName
}

function Resolve-InstallRoot {
    param([string]$Requested)
    if ($Requested) {
        return [IO.Path]::GetFullPath($Requested)
    }
    return Join-Path (Get-Location).Path "optogram"
}

function Assert-SafeRoot {
    param([string]$Path)
    $full = [IO.Path]::GetFullPath($Path)
    $drive = [IO.Path]::GetPathRoot($full)
    if ($full.TrimEnd('\') -eq $drive.TrimEnd('\')) {
        throw "A drive root is not a valid installation directory"
    }
    if ($full -match '^[A-Z]:\\Windows(\\|$)' -or $full -match '^[A-Z]:\\Program Files') {
        throw "Refusing a system directory: $full"
    }
}

$Root = Resolve-InstallRoot $Root
Assert-SafeRoot $Root
$statePath = Join-Path $Root "install-state.json"

$previousState = $null
if (Test-Path $statePath) {
    try {
        $previousState = Get-Content -Raw $statePath | ConvertFrom-Json
    } catch {
        $previousState = $null
    }
}

# Inherit persisted settings when flags / env vars are omitted on re-run or update.
$resolvedProfile = if ($Profile) {
    $Profile
} elseif ($env:OPTOGRAM_PROFILE) {
    $env:OPTOGRAM_PROFILE
} elseif ($previousState -and $previousState.profile -in @("core", "full")) {
    $previousState.profile
} else {
    "full"
}
if ($resolvedProfile -notin @("core", "full")) {
    throw "Invalid profile '$resolvedProfile'. Expected 'core' or 'full'."
}

$resolvedWhisper = if ($WhisperModel) {
    $WhisperModel
} elseif ($env:OPTOGRAM_WHISPER_MODEL) {
    $env:OPTOGRAM_WHISPER_MODEL
} elseif ($previousState -and $previousState.whisperModel -in @("small", "large-v3", "none")) {
    $previousState.whisperModel
} elseif ($resolvedProfile -eq "core") {
    "none"
} else {
    "small"
}
if ($resolvedProfile -eq "core") {
    $resolvedWhisper = "none"
}
if ($resolvedWhisper -notin @("small", "large-v3", "none")) {
    throw "Invalid whisper model '$resolvedWhisper'. Expected 'small', 'large-v3', or 'none'."
}

$previousRepo = $null
if ($previousState -and $previousState.source -and $previousState.source.repo) {
    $previousRepo = [string]$previousState.source.repo
}
$githubRepo = if ($Repo) {
    $Repo
} elseif ($env:OPTOGRAM_REPO) {
    $env:OPTOGRAM_REPO
} elseif ($previousRepo) {
    $previousRepo
} else {
    "NAnD71/optogram"
}
if ($githubRepo -ieq "NAnD71/vidskim") { $githubRepo = "NAnD71/optogram" }

$plan = [ordered]@{
    root = $Root
    profile = $resolvedProfile
    whisperModel = $resolvedWhisper
    sourceMode = $(if ($remoteMode) { "github" } else { "local" })
    repo = $githubRepo
    reusingExistingState = [bool]$previousState
    app = Join-Path $Root "app"
    python = Join-Path $Root "runtime\venv\Scripts\python.exe"
    data = Join-Path $Root "data"
    cache = Join-Path $Root "cache"
    globalPathModified = $false
    globalPackageInstall = $false
    openCodeProject = $OpenCodeProject
}
if ($DryRun) {
    $plan | ConvertTo-Json -Depth 5
    return
}
if ((Test-Path $Root) -and (Get-ChildItem -Force $Root | Select-Object -First 1) -and -not (Test-Path $statePath)) {
    throw "Refusing to use a non-empty directory without install-state.json: $Root (choose an empty directory, remove existing files, or move pre-seeded caches in after install)"
}

$directories = @(
    $Root, "$Root\app", "$Root\bin", "$Root\cache\temp", "$Root\cache\downloads",
    "$Root\cache\uv", "$Root\cache\models", "$Root\data\sessions", "$Root\data\private",
    "$Root\home", "$Root\logs", "$Root\run", "$Root\runtime", "$Root\backups"
)
foreach ($directory in $directories) {
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
}

# Every package manager and model cache used by the installer is redirected.
$env:HOME = "$Root\home"
$env:TEMP = "$Root\cache\temp"
$env:TMP = "$Root\cache\temp"
$env:UV_CACHE_DIR = "$Root\cache\uv"
$env:UV_PYTHON_INSTALL_DIR = "$Root\runtime\python"
$env:UV_PYTHON_BIN_DIR = "$Root\runtime\python-bin"
$env:PIP_CACHE_DIR = "$Root\cache\pip"
$env:PYTHONPYCACHEPREFIX = "$Root\cache\pyc"
$env:PYTHONIOENCODING = "utf-8"
$env:HF_HOME = "$Root\cache\models\hf"
$env:HF_HUB_CACHE = "$Root\cache\models\hf\hub"
$env:XDG_CACHE_HOME = "$Root\cache\xdg"
$env:OPTOGRAM_HOME = $Root
$env:OPTOGRAM_REAL_HOME = $env:USERPROFILE
$env:PATH = "$Root\bin;$Root\runtime\venv\Scripts;$env:PATH"

$profileChanged = $previousState -and $previousState.profile -and ($previousState.profile -ne $resolvedProfile)
if ($previousState -and ($RebuildRuntime -or $profileChanged)) {
    $owned = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.ExecutablePath -and $_.ExecutablePath.StartsWith($Root, [StringComparison]::OrdinalIgnoreCase)
    }
    foreach ($process in $owned) {
        Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

$sourceMeta = $null
if ($remoteMode) {
    $sourceRoot = Get-RemoteSource -DestDir "$Root\cache\downloads\src" -RepoSlug $githubRepo
    $sourceMeta = [ordered]@{
        type = "github"
        repo = $githubRepo
        ref = $(if ($Version) { $Version } else { "main" })
        commit = $null
    }
} else {
    $gitMeta = Get-LocalGitMeta -RepoDir $sourceRoot
    $sourceMeta = [ordered]@{
        type = "local"
        localPath = [IO.Path]::GetFullPath($sourceRoot)
        repo = $(if ($gitMeta.repo) { $gitMeta.repo } else { $githubRepo })
        ref = $gitMeta.branch
        commit = $gitMeta.commit
    }
}

if (Test-Path "$Root\app") {
    Remove-Item -Recurse -Force "$Root\app"
}
New-Item -ItemType Directory -Path "$Root\app" -Force | Out-Null
foreach ($name in @("pyproject.toml", "README.md", "src", "skills", "integrations")) {
    $source = Join-Path $sourceRoot $name
    if (-not (Test-Path $source)) {
        throw "Missing source item: $source"
    }
    Copy-Item $source -Destination "$Root\app" -Recurse -Force
}
Copy-Item (Join-Path $sourceRoot "scripts\uninstall.ps1") -Destination "$Root\uninstall.ps1" -Force

$uv = $null
$uvCommand = Get-Command uv -ErrorAction SilentlyContinue
if ($uvCommand) {
    $uv = $uvCommand.Source
} elseif (Test-Path "$Root\runtime\uv") {
    $uv = Get-ChildItem "$Root\runtime\uv" -Recurse -Filter uv.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName
}
if (-not $uv) {
    $architecture = if ($env:PROCESSOR_ARCHITECTURE -eq "ARM64") { "aarch64" } else { "x86_64" }
    $archive = "$Root\cache\downloads\uv.zip"
    $sumsFile = "$Root\cache\downloads\uv.zip.sha256"
    $uri = "https://github.com/astral-sh/uv/releases/latest/download/uv-$architecture-pc-windows-msvc.zip"
    Invoke-WebRequest -Uri $uri -OutFile $archive
    Invoke-WebRequest -Uri "$uri.sha256" -OutFile $sumsFile
    $uvExpected = ((Get-Content -Raw $sumsFile).Trim() -split '\s+')[0]
    Assert-Sha256 -FilePath $archive -ExpectedHash $uvExpected -Label "uv-$architecture-pc-windows-msvc.zip"
    Expand-Archive -Path $archive -DestinationPath "$Root\runtime\uv" -Force
    $uv = Get-ChildItem "$Root\runtime\uv" -Recurse -Filter uv.exe | Select-Object -First 1 -ExpandProperty FullName
}
if (-not $uv) {
    throw "Unable to locate a portable uv executable"
}

$whisperEst = switch ($resolvedWhisper) {
    "small"    { "~460 MB (downloaded during install -> cache/models/hf)" }
    "large-v3" { "~3.0 GB (downloaded during install -> cache/models/hf)" }
    default    { "skipped (0 MB)" }
}
$pkgEstimate = if ($resolvedProfile -eq "full") { "~270 MB (fastmcp, Pillow, RapidOCR, faster-whisper)" } else { "~90 MB (fastmcp, Pillow, RapidOCR)" }
Write-Host ""
Write-Host "optogram portable install ($resolvedProfile, whisper=$resolvedWhisper) -> $Root" -ForegroundColor Cyan
Write-Host "  Large downloads (all under portable root):" -ForegroundColor DarkGray
Write-Host "    - Isolated Python 3.12     ~35 MB  (reused if already cached)" -ForegroundColor DarkGray
Write-Host "    - Python packages [$resolvedProfile]  $pkgEstimate" -ForegroundColor DarkGray
if (-not $SkipDoctor) {
    Write-Host "    - FFmpeg + FFprobe         ~100 MB (portable archive -> bin/)" -ForegroundColor DarkGray
    Write-Host "    - yt-dlp                   ~16 MB  (portable binary  -> bin/)" -ForegroundColor DarkGray
    Write-Host "    - Whisper model [$resolvedWhisper]   $whisperEst" -ForegroundColor DarkGray
}
Write-Host ""

& $uv python install 3.12
if ($LASTEXITCODE -ne 0) { throw "uv python install failed" }
$python = "$Root\runtime\venv\Scripts\python.exe"
$profileChanged = $previousState -and $previousState.profile -and ($previousState.profile -ne $resolvedProfile)
if ($RebuildRuntime -or $profileChanged) {
    & $uv venv --clear --python 3.12 "$Root\runtime\venv"
} elseif (-not (Test-Path $python)) {
    & $uv venv --python 3.12 "$Root\runtime\venv"
} else {
    Write-Output "Reusing the existing portable venv; changed packages will be updated in place."
}
if ($LASTEXITCODE -ne 0) { throw "uv venv failed" }
$package = "${Root}\app[${resolvedProfile}]"
& $uv pip install --python $python $package
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed" }

$launcher = @'
@echo off
setlocal
set "OPTOGRAM_HOME=%~dp0"
set "OPTOGRAM_LAUNCHER=1"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONPYCACHEPREFIX=%~dp0cache\pyc"
set "PIP_CACHE_DIR=%~dp0cache\pip"
set "UV_CACHE_DIR=%~dp0cache\uv"
set "TEMP=%~dp0cache\temp"
set "TMP=%~dp0cache\temp"
set "HF_HOME=%~dp0cache\models\hf"
set "HF_HUB_CACHE=%~dp0cache\models\hf\hub"
set "XDG_CACHE_HOME=%~dp0cache\xdg"
set "PATH=%~dp0bin;%~dp0runtime\venv\Scripts;%PATH%"
if not exist "%~dp0cache\temp" mkdir "%~dp0cache\temp"
"%~dp0runtime\venv\Scripts\python.exe" -m optogram.cli %*
set "BW_EXIT=%ERRORLEVEL%"
if not "%BW_EXIT%"=="0" exit /b %BW_EXIT%
if exist "%~dp0cache\temp\pending-handoff.txt" goto :run_handoff
if exist "%~dp0cache\temp\pending-update.ps1" goto :run_update
exit /b 0
:run_handoff
set "BW_HANDOFF="
set /p "BW_HANDOFF="<"%~dp0cache\temp\pending-handoff.txt"
del /f /q "%~dp0cache\temp\pending-handoff.txt" >nul 2>nul
if not defined BW_HANDOFF exit /b 0
if not exist "%BW_HANDOFF%" exit /b 0
set "BW_PS=powershell"
where pwsh >nul 2>nul && set "BW_PS=pwsh"
%BW_PS% -NoProfile -ExecutionPolicy Bypass -File "%BW_HANDOFF%"
set "BW_EXIT=%ERRORLEVEL%"
if defined BW_HANDOFF if exist "%BW_HANDOFF%" del /f /q "%BW_HANDOFF%" >nul 2>nul
exit /b %BW_EXIT%
:run_update
set "BW_PS=powershell"
where pwsh >nul 2>nul && set "BW_PS=pwsh"
%BW_PS% -NoProfile -ExecutionPolicy Bypass -File "%~dp0cache\temp\pending-update.ps1"
set "BW_EXIT=%ERRORLEVEL%"
del /f /q "%~dp0cache\temp\pending-update.ps1" >nul 2>nul
exit /b %BW_EXIT%
'@
$launcherPath = "$Root\optogram.cmd"
$existingLauncher = if (Test-Path $launcherPath) { Get-Content -Raw $launcherPath } else { "" }
if ($existingLauncher.Trim() -ne $launcher.Trim()) {
    Set-Content -Path $launcherPath -Value $launcher -Encoding ascii
}

$configurations = @()
if ($previousState -and $previousState.openCodeConfigs) {
    $configurations = @($previousState.openCodeConfigs)
}
$targetConfigDirs = @()
if ($Global) {
    $globalDir = Join-Path $env:USERPROFILE ".config\opencode"
    New-Item -ItemType Directory -Force -Path $globalDir | Out-Null
    $targetConfigDirs += $globalDir
}
if ($OpenCodeProject) {
    $project = [IO.Path]::GetFullPath($OpenCodeProject)
    if (-not (Test-Path $project -PathType Container)) {
        throw "OpenCode project does not exist: $project"
    }
    $targetConfigDirs += $project
}
foreach ($targetDir in ($targetConfigDirs | Select-Object -Unique)) {
    $configPath = Join-Path $targetDir "opencode.json"
    if ((Test-Path (Join-Path $targetDir "opencode.jsonc")) -and -not (Test-Path $configPath)) {
        throw "opencode.jsonc requires manual integration; add the printed plugin entry instead"
    }
    if (Test-Path $configPath) {
        $backup = Join-Path "$Root\backups" ("opencode-" + [guid]::NewGuid().ToString("N") + ".json")
        Copy-Item $configPath $backup
        $config = Get-Content -Raw $configPath | ConvertFrom-Json
    } else {
        $config = [pscustomobject]@{
            '$schema' = "https://opencode.ai/config.json"
            plugins = @()
        }
    }
    if (-not ($config.PSObject.Properties.Name -contains "plugins")) {
        $config | Add-Member -NotePropertyName plugins -NotePropertyValue @()
    }
    $pluginPath = "$Root\app\integrations\opencode"
    $remaining = @($config.plugins | Where-Object { $_.options.root -ne $Root -and $_.package -ne $pluginPath })
    $entry = [pscustomobject]@{
        package = $pluginPath
        options = [pscustomobject]@{ root = $Root }
    }
    $config.plugins = @($remaining + $entry)
    $config | ConvertTo-Json -Depth 30 | Set-Content -Path $configPath -Encoding utf8
    $configurations = @($configurations + $configPath | Select-Object -Unique)
}

$previousHarnessConfigs = @{}
if ($previousState -and $previousState.harnessConfigs) {
    $previousHarnessConfigs = $previousState.harnessConfigs
}
$installedAt = if ($previousState -and $previousState.installedAt) {
    $previousState.installedAt
} else {
    [DateTimeOffset]::Now.ToString("o")
}
$nowIso = [DateTimeOffset]::Now.ToString("o")
$appVersion = (& $python -m optogram.cli version 2>$null | Select-Object -First 1)
if (-not $appVersion) { $appVersion = "0.1.0" }

$state = [ordered]@{
    version = 2
    root = $Root
    profile = $resolvedProfile
    whisperModel = $resolvedWhisper
    appVersion = $appVersion.Trim()
    source = $sourceMeta
    installedAt = $installedAt
    updatedAt = $nowIso
    openCodeConfigs = $configurations
    harnessConfigs = $previousHarnessConfigs
}
$state | ConvertTo-Json -Depth 10 | Set-Content -Path $statePath -Encoding utf8

& $python -m optogram.cli paths | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Runtime smoke test failed" }

$hasRecordedHarnesses = ($configurations.Count -gt 0) -or (
    $previousHarnessConfigs -and @(($previousHarnessConfigs | Get-Member -MemberType NoteProperty -ErrorAction SilentlyContinue)).Count -gt 0
)

if ($Reconfigure) {
    $reconfigArgs = @("-m", "optogram.cli", "reconfigure", "--profile", $resolvedProfile, "--whisper-model", $resolvedWhisper)
    if ($SkipDoctor) { $reconfigArgs += "--skip-doctor" }
    & $python @reconfigArgs | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "Reconfiguration failed" }
} elseif ($Agent -and $Agent.Count -gt 0) {
    $setupArgs = @("-m", "optogram.cli", "setup")
    foreach ($a in $Agent) { $setupArgs += @("--agent", $a) }
    & $python @setupArgs | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "Harness setup failed" }
} elseif ($previousState -and $hasRecordedHarnesses) {
    & $python -m optogram.cli setup --sync | Out-Host
    if ($LASTEXITCODE -ne 0) { Write-Warning "Harness sync reported an error; run '$Root\optogram.cmd setup --sync' manually." }
} elseif ($Yes) {
    & $python -m optogram.cli setup --yes | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "Harness setup failed" }
} elseif ($remoteMode -and -not $Global -and -not $OpenCodeProject) {
    & $python -m optogram.cli setup --whisper-model $resolvedWhisper | Out-Host
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Harness setup did not complete; run '$Root\optogram.cmd setup' manually."
    }
}

if (-not $SkipDoctor) {
    & $python -m optogram.cli doctor --fix --whisper-model $resolvedWhisper
    if ($LASTEXITCODE -ne 0) {
        throw "Portable dependency setup failed. Fix the reported network issue and rerun the installer; the existing root can be resumed safely."
    }
}
if (-not $KeepInstallCache) {
    & $uv cache clean
    Remove-Item -Path "$Root\cache\downloads\*" -Recurse -Force -ErrorAction SilentlyContinue
}

# Re-read final state so openCodeConfigs reflects any harness setup changes.
$finalState = Get-Content -Raw $statePath | ConvertFrom-Json
[ordered]@{
    installed = $true
    root = $Root
    profile = $finalState.profile
    whisperModel = $finalState.whisperModel
    source = $finalState.source
    launcher = "$Root\optogram.cmd"
    uninstall = "pwsh -File '$Root\uninstall.ps1'"
    openCodeConfigs = @($finalState.openCodeConfigs)
    writableDataOutsideRoot = $false
} | ConvertTo-Json -Depth 10
