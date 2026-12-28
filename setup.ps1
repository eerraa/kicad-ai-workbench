#!/usr/bin/env pwsh
<#
.SYNOPSIS
  Non-invasive, idempotent setup for KiCad AI Workbench (Windows 10/11 x64 + KiCad 10.0.x).

.DESCRIPTION
  Default `pwsh -NoProfile -File setup.ps1` (no flags) installs ONLY the lightweight
  core verification environment inside this folder:
    - Python 3.12 venv + editable `kicad-ai-workbench` package (Apache-2.0 core; no AGPL PyMuPDF)
    - SHA-256 verified `kicad-happy` release archive
    - Verified Git-tracked single-source entry skill `skills/kicad-verify-route/SKILL.md`
    - CLI with independent SVG/PNG support (CairoSVG)
    - `kai doctor` check (core green; optional extensions reported as "absent")

  No Visual Studio Build Tools (MSVC), no JRE/Freerouting, no third-party host config
  mutations, and no deletion of existing user files occur unless explicitly opted in.

  Optional toolchain extensions:
    -WithFreerouting      Download SHA-256 verified Freerouting JAR + portable Temurin JRE
    -WithNative           Compile & register MSVC x64 native PCB kernels (warns if MSVC absent)
    -RequireNative        Fail instead of warning when -WithNative cannot find MSVC x64
    -WithAnalysis         Install the pinned local PCB analysis engine
    -WithPyMuPDF          Install the optional AGPL-3.0 `pymupdf` PNG renderer and PDF text reader

  Optional host integrations (delegated to ownership-checked `kai integrate install`):
    -GlobalSkill          Junction kicad-verify-route into ~/.agents/skills and ~/.claude/skills
    -AddToPath            Add <workbench>\bin to the Windows HKCU user PATH (Git checkout only)

.EXAMPLE
  pwsh -NoProfile -File setup.ps1
  pwsh -NoProfile -File setup.ps1 -WithFreerouting -WithNative
  pwsh -NoProfile -File setup.ps1 -GlobalSkill -AddToPath
#>
[CmdletBinding()]
param(
    [switch]$WithFreerouting,
    [switch]$WithNative,
    [switch]$RequireNative,
    [switch]$WithAnalysis,
    [switch]$WithPyMuPDF,
    [switch]$GlobalSkill,
    [switch]$AddToPath,
    [string]$KiCadBin = ""
)
$ErrorActionPreference = "Stop"
$wb = $PSScriptRoot
$lock = Get-Content -LiteralPath "$wb\tools\lock.json" -Raw | ConvertFrom-Json
function Step($m) { Write-Host "==> $m" -ForegroundColor Cyan }
function Need($cmd, $hint) { if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) { throw "missing $cmd ($hint)" } }
$closeHint = "Close running workbench commands and retry setup.ps1."
function Get-FolderUsers($dir, $startedBefore = $null) {
    $prefix = "$dir\"
    @(Get-Process | Where-Object {
        $mods = try { @($_.Modules.FileName) } catch { @() }
        if (-not @($mods | Where-Object { $_ -and $_.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) }).Count) { return $false }
        if ($null -eq $startedBefore) { return $true }
        $start = try { $_.StartTime } catch { $null }
        -not $start -or $start -lt $startedBefore } |
        ForEach-Object {
            $cmd = (Get-CimInstance Win32_Process -Filter "ProcessId=$($_.Id)").CommandLine
            "  PID $($_.Id): $(if ($cmd) { $cmd } else { $_.Path })" })
}
function New-Aside($dir, $name) {
    [pscustomobject]@{ Dir = $dir; Path = "$wb\tools\.replaced-$name-$([guid]::NewGuid().ToString('N').Substring(0, 8))"; Moved = $null }
}
function Move-Aside($moved) {
    $users = Get-FolderUsers $moved.Dir
    if ($users) { throw "$($moved.Dir) is in use, so it was left as it is. $closeHint`nRunning from it:`n$($users -join "`n")" }
    try { Move-Item -LiteralPath $moved.Dir -Destination $moved.Path -ErrorAction Stop }
    catch { throw "$($moved.Dir) could not be moved aside, so it was left as it is ($($_.Exception.Message)). $closeHint" }
    $moved.Moved = Get-Date
}
function Restore-Aside($moved) {
    try {
        if (Test-Path -LiteralPath $moved.Dir) { Remove-Item -LiteralPath $moved.Dir -Recurse -Force -ErrorAction Stop }
        Move-Item -LiteralPath $moved.Path -Destination $moved.Dir -ErrorAction Stop
        Write-Warning "restored the previous $($moved.Dir)"
    } catch { Write-Warning "could not restore the previous $($moved.Dir) ($($_.Exception.Message)); it is kept at $($moved.Path)" }
}
function Remove-Aside($moved) {
    $users = Get-FolderUsers $moved.Dir $moved.Moved
    if ($users) { Write-Warning "the replaced copy $($moved.Path) may still be in use, so it was kept; remove it after closing:`n$($users -join "`n")"; return }
    try { Remove-Item -LiteralPath $moved.Path -Recurse -Force -ErrorAction Stop }
    catch { Write-Warning "could not remove the replaced copy $($moved.Path) ($($_.Exception.Message)); remove it by hand" }
}

Step "prerequisites"
if (-not $IsWindows) { throw "setup.ps1 supports Windows 10/11 x64 only (the validated platform)" }
if ($PSVersionTable.PSVersion.Major -lt 7) { throw "PowerShell 7+ required (pwsh)" }
if ($wb.Contains("'")) { throw "workbench path must not contain a single quote: $wb" }
if ($wb.Contains("#")) { throw "workbench path must not contain '#' (uv cannot install editable package from it): $wb" }
Need uv "https://docs.astral.sh/uv/ (winget install astral-sh.uv)"
Need git "https://git-scm.com/"

$portable = (Test-Path -LiteralPath "$wb\.kai-portable") -or !(Test-Path -LiteralPath "$wb\.git")
if ($portable -and $AddToPath) { throw "Portable releases use kai.ps1. Use a Git checkout for -AddToPath." }

function Install-Workbench {
    Step "KiCad, pinned tools and editable Python environment"
    $bootstrap = @("-I", "-X", "utf8", "$wb\bootstrap.py")
    if ($WithAnalysis) { $bootstrap += "--with-analysis" }
    if ($WithPyMuPDF) { $bootstrap += "--with-pymupdf" }
    if ($KiCadBin) { $bootstrap += @("--kicad-bin", $KiCadBin) }
    # Bootstrap outside any moved editable install. Do not import its old package.
    uv run --no-config --no-project --isolated --python $lock.python.version python @bootstrap
    if ($LASTEXITCODE -ne 0) { throw "Workbench bootstrap failed. $closeHint" }
    $venvPy = "$wb\.venv\Scripts\python.exe"
    if ($KiCadBin) { $env:KAI_KICAD_BIN = (Resolve-Path -LiteralPath $KiCadBin).Path }

    function Fetch($url, $dest, $sha) {
        if ((Test-Path $dest) -and ((Get-FileHash $dest -Algorithm SHA256).Hash.ToLower() -eq $sha)) { return }
        New-Item -ItemType Directory -Force (Split-Path $dest) | Out-Null
        $part = "$dest.$([guid]::NewGuid().ToString('N')).part"
        try {
            Invoke-WebRequest -Uri $url -OutFile $part -UseBasicParsing -TimeoutSec 120
            $got = (Get-FileHash -LiteralPath $part -Algorithm SHA256).Hash.ToLower()
            if ($got -ne $sha) { throw "SHA-256 mismatch for $url" }
            Move-Item -LiteralPath $part -Destination $dest -Force
        } finally {
            if (Test-Path -LiteralPath $part) { Remove-Item -LiteralPath $part -Force }
        }
    }

    if ($WithFreerouting) {
        Step "Freerouting JAR (opt-in, experimental)"
        Fetch $lock.freerouting.url "$wb\tools\$($lock.freerouting.file)" $lock.freerouting.sha256

        Step "portable JRE (opt-in for Freerouting)"
        $jre = "$wb\tools\jre"; $marker = "lock-sha256.txt"
        $jreSha = if ((Test-Path "$jre\$marker") -and (Get-ChildItem "$jre\*\bin\java.exe" -ErrorAction SilentlyContinue)) {
            (Get-Content -LiteralPath "$jre\$marker" -Raw).Trim() }
        if ($jreSha -ne $lock.jre.sha256) {
            Write-Host "installing JRE $($lock.jre.url)"
            $zip = Join-Path $scratch "kai-jre-$([guid]::NewGuid().ToString('N')).zip"
            Fetch $lock.jre.url $zip $lock.jre.sha256
            $staging = "$wb\tools\.staging-jre-$([guid]::NewGuid().ToString('N').Substring(0, 8))"
            $moved = New-Aside $jre "jre"; $ok = $false
            try {
                Expand-Archive $zip -DestinationPath $staging
                if (@(Get-ChildItem "$staging\*\bin\java.exe").Count -ne 1) { throw "the JRE archive does not hold exactly one <dir>\bin\java.exe" }
                [IO.File]::WriteAllText("$staging\$marker", $lock.jre.sha256)
                if (Test-Path -LiteralPath $jre) { Move-Aside $moved }
                Move-Item -LiteralPath $staging -Destination $jre -ErrorAction Stop
                $ok = $true
            } finally {
                if (-not $ok) {
                    if (Test-Path -LiteralPath $moved.Path) { Restore-Aside $moved }
                    if (Test-Path -LiteralPath $staging) { Remove-Item -LiteralPath $staging -Recurse -Force }
                }
                Remove-Item -LiteralPath $zip -Force
            }
            if (Test-Path -LiteralPath $moved.Path) { Remove-Aside $moved }
        }
    }

    if (!$portable) {
        Step "materialize native PATH launcher (bin/kai.exe)"
        & $venvPy -I -X utf8 -c "from pathlib import Path; from kai.integrate import ensure_bin_launcher; print(ensure_bin_launcher(Path(r'$wb')))"
        if ($LASTEXITCODE -ne 0) { throw "failed to materialize bin/kai.exe" }
    }

    if ($WithNative -or $RequireNative) {
        Step "native PCB kernels (opt-in MSVC x64: geodesic, route)"
        foreach ($op in "geodesic", "route") {
            & $venvPy -I -X utf8 -m kai.pcb_native.build --operation $op --register
            if ($LASTEXITCODE -ne 0) {
                if ($RequireNative) { throw "native $op kernel build/registration failed" }
                Write-Warning "native $op kernel build skipped/failed (MSVC x64 Build Tools may be absent); grid router stays disabled."
            }
        }
    }

    function Invoke-Integrate([string]$target) {
        $argsList = @("-I", "-X", "utf8", "-m", "kai", "integrate", "install", $target)
        & $venvPy @argsList
        if ($LASTEXITCODE -ne 0) { throw "kai integrate install $target failed" }
    }

    if ($GlobalSkill) { Step "integrate global entry skill"; Invoke-Integrate "skill" }
    if ($AddToPath) { Step "integrate user PATH"; Invoke-Integrate "path" }

    Step "doctor"
    & $venvPy -I -X utf8 -m kai doctor
    exit $LASTEXITCODE
}

$users = Get-FolderUsers "$wb\.venv"
if ($users) { throw "The environment is in use. $closeHint" }
$scratch = $wb
$folders = if ($portable) { ".kai-state", "tmp" } else { ".tmp" }
foreach ($folder in $folders) {
    $scratch = Join-Path $scratch $folder
    $entry = [IO.Directory]::CreateDirectory($scratch)
    if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Refusing linked scratch: $scratch" }
}
$saved = $env:TEMP, $env:TMP, $env:TMPDIR, $env:KAI_KICAD_BIN
try {
    $env:TEMP = $env:TMP = $env:TMPDIR = $scratch
    Install-Workbench
} finally {
    $env:TEMP, $env:TMP, $env:TMPDIR, $env:KAI_KICAD_BIN = $saved
}
