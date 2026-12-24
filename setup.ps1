#!/usr/bin/env pwsh
<#
.SYNOPSIS
  Non-invasive, idempotent setup for KiCad AI Workbench (Windows 10/11 x64 + KiCad 10.0.x).

.DESCRIPTION
  Default `pwsh -NoProfile -File setup.ps1` (no flags) installs ONLY the lightweight
  core verification environment inside this folder:
    - Python 3.12 venv + editable `kicad-ai-workbench` package (Apache-2.0 core; no AGPL PyMuPDF)
    - Pinned `kicad-happy` clone (only fetches if not already at pinned commit)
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
    -WithPyMuPDF          Explicitly install optional AGPL-3.0 `pymupdf` PNG fallback

  Optional host integrations (delegated to ownership-checked `kai integrate install`):
    -GlobalSkill          Junction kicad-verify-route into ~/.agents/skills and ~/.claude/skills
    -AddToPath            Add <workbench>\bin to the Windows HKCU user PATH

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
$wb = Split-Path -Parent $MyInvocation.MyCommand.Path
$lock = Get-Content "$wb\tools\lock.json" -Raw | ConvertFrom-Json
function Step($m) { Write-Host "==> $m" -ForegroundColor Cyan }
function Need($cmd, $hint) { if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) { throw "missing $cmd ($hint)" } }
function Write-Utf8IfChanged($path, $text) {
    New-Item -ItemType Directory -Force (Split-Path $path) | Out-Null
    $old = if (Test-Path $path) { [IO.File]::ReadAllText($path) } else { $null }
    if ($old -cne $text) { [IO.File]::WriteAllText($path, $text, [Text.UTF8Encoding]::new($false)) }
}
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

$settingsPath = "$wb\kai.settings.json"
$settings = if (Test-Path $settingsPath) { Get-Content $settingsPath -Raw | ConvertFrom-Json -AsHashtable } else { [ordered]@{} }
function Test-KiCadBin($dir) { $dir -and (Test-Path "$dir\kicad-cli.exe") -and (Test-Path "$dir\python.exe") }
if ($KiCadBin) {
    if (-not (Test-KiCadBin $KiCadBin)) { throw "kicad-cli.exe/python.exe not found in -KiCadBin $KiCadBin" }
    $KiCadBin = (Resolve-Path -LiteralPath $KiCadBin).Path
} else {
    $candidates = @($settings["kicad_bin"], "C:\Program Files\KiCad\10.0\bin") +
        @(Get-ChildItem "C:\Program Files\KiCad\*\bin" -Directory -ErrorAction SilentlyContinue |
            Sort-Object { try { [version]$_.Parent.Name } catch { [version]"0.0" } } -Descending |
            ForEach-Object FullName)
    $KiCadBin = $candidates | Where-Object { Test-KiCadBin $_ } | Select-Object -First 1
    if (-not $KiCadBin) { throw "KiCad 10 not found; install it or pass -KiCadBin <KiCad>\bin" }
}
function Invoke-KiCadVersionIsolated([string]$cliPath, [int]$timeoutSec = 30) {
    $tmpIso = Join-Path ([IO.Path]::GetTempPath()) ("kai-setup-kicad-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
    New-Item -ItemType Directory -Force $tmpIso | Out-Null
    $outFile = Join-Path $tmpIso "stdout.txt"
    $errFile = Join-Path $tmpIso "stderr.txt"
    $psi = [System.Diagnostics.ProcessStartInfo]::new($cliPath, "version")
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.Environment["KICAD_CONFIG_HOME"] = (Join-Path $tmpIso "cfg")
    $psi.Environment["KICAD_CACHE_HOME"] = (Join-Path $tmpIso "cache")
    $psi.Environment["TEMP"] = $tmpIso
    $psi.Environment["TMP"] = $tmpIso
    $proc = [System.Diagnostics.Process]::Start($psi)
    try {
        $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
        $stderrTask = $proc.StandardError.ReadToEndAsync()
        if (-not $proc.WaitForExit($timeoutSec * 1000)) {
            try { $proc.Kill($true) } catch {}
            throw "kicad-cli version timed out after ${timeoutSec}s ($cliPath)"
        }
        return $stdoutTask.GetAwaiter().GetResult().Trim()
    } finally {
        $proc.Dispose()
        Remove-Item -LiteralPath $tmpIso -Recurse -Force -ErrorAction SilentlyContinue
    }
}
$kicadVersion = Invoke-KiCadVersionIsolated "$KiCadBin\kicad-cli.exe" 30
if ($kicadVersion -notmatch '^(\d+)\.(\d+)') { throw "cannot read the KiCad version from $KiCadBin\kicad-cli.exe" }
if ($Matches[1] -ne "10") { Write-Warning "KiCad $kicadVersion found; the workbench is validated with KiCad 10.0.x only" }
Write-Host "KiCad $kicadVersion at $KiCadBin"
$settings["kicad_bin"] = $KiCadBin
$settings["kicad_settings_version"] = "$($Matches[1]).$($Matches[2])"
Write-Utf8IfChanged $settingsPath (($settings | ConvertTo-Json) + "`n")

Step "python venv + kicad-ai-workbench package"
$venv = "$wb\.venv"; $venvPy = "$venv\Scripts\python.exe"; $site = "$venv\Lib\site-packages"
$want = $lock.python.version
$extras = @("render-cairo")
if ($WithAnalysis) { $extras += "analysis" }
if ($WithPyMuPDF) { $extras += "render-pymupdf" }
$pkgSpec = if ($extras.Count) { "$wb[$($extras -join ',')]" } else { $wb }

$changes = @()
$have = if ((Test-Path $venvPy) -and (Test-Path "$venv\pyvenv.cfg") -and
            ((Get-Content -LiteralPath "$venv\pyvenv.cfg" -Raw) -match '(?m)^\s*version_info\s*=\s*(\S+)')) { $Matches[1] }
if (-not ($have -and ($have -eq $want -or $have.StartsWith("$want.")))) { $changes += "Python $(if ($have) { $have } else { 'none' }) -> $want" }
$haveKai = @(Get-ChildItem "$site\kicad_ai_workbench-*.dist-info" -Directory -ErrorAction SilentlyContinue)
$release = (Select-String -LiteralPath "$wb\pyproject.toml" -Pattern '^version\s*=\s*"([^"]+)"').Matches.Groups[1].Value
if ($haveKai.Count -ne 1 -or $haveKai[0].Name -ne "kicad_ai_workbench-$release.dist-info" -or
    -not (Test-Path "$venv\Scripts\kai.exe") -or
    -not (Test-Path "$venv\Scripts\kai-pdftotext.exe") -or
    -not (Test-Path "$venv\Scripts\kai-pdfinfo.exe")) {
    $changes += "kicad-ai-workbench entrypoints missing/outdated in .venv"
}
if (-not (Test-Path -LiteralPath "$site\cairosvg\__init__.py")) { $changes += "CairoSVG" }
if ($WithAnalysis) {
    $kctPin = ($lock.kicad_tools.pip -replace '^kicad-tools(?:\[[^\]]*\])?==', '')
    $haveKct = @(Get-ChildItem "$site\kicad_tools-*.dist-info" -Directory -ErrorAction SilentlyContinue |
        ForEach-Object { $_.Name -replace '^kicad_tools-(.+)\.dist-info$', '$1' })
    if ($haveKct.Count -ne 1 -or $haveKct[0] -ne $kctPin) { $changes += "kicad-tools -> $kctPin" }
}
if ($WithPyMuPDF) {
    $pmPin = ($lock.pymupdf.pip -replace '^pymupdf==', '')
    $havePm = @(Get-ChildItem "$site\pymupdf-*.dist-info" -Directory -ErrorAction SilentlyContinue |
        ForEach-Object { $_.Name -replace '^pymupdf-(.+)\.dist-info$', '$1' })
    if ($havePm.Count -ne 1 -or $havePm[0] -ne $pmPin) { $changes += "pymupdf -> $pmPin" }
}
if ($changes) {
    $moved = New-Aside $venv "venv"; $ok = $false
    try {
        if (-not ($have -and ($have -eq $want -or $have.StartsWith("$want.")))) {
            if (Test-Path -LiteralPath $venv) {
                Write-Host "replacing .venv: $($changes -join '; ')"
                Move-Aside $moved
            }
            uv venv --python $want $venv
            if ($LASTEXITCODE -ne 0) { throw "uv venv --python $want failed" }
        }
        uv pip install --python $venvPy --reinstall-package kicad-ai-workbench -e $pkgSpec
        if ($LASTEXITCODE -ne 0) { throw "uv pip install -e $pkgSpec failed" }
        $ok = $true
    } finally {
        if (-not $ok -and (Test-Path -LiteralPath $moved.Path)) { Restore-Aside $moved }
    }
    if (Test-Path -LiteralPath $moved.Path) { Remove-Aside $moved }
}

Step "kicad-happy (pinned commit)"
$kh = "$wb\tools\kicad-happy"
$prevGitPrompt = $env:GIT_TERMINAL_PROMPT
$env:GIT_TERMINAL_PROMPT = "0"
try {
    if (-not (Test-Path "$kh\.git")) {
        git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=60 clone --quiet $lock.kicad_happy.repo $kh
        if ($LASTEXITCODE -ne 0) { throw "git clone kicad-happy failed" }
    }
    $curCommit = (git -C $kh rev-parse HEAD 2>$null)
    if ($curCommit -ne $lock.kicad_happy.commit) {
        git -C $kh -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=60 fetch --quiet origin $lock.kicad_happy.commit 2>$null
        git -C $kh checkout --quiet $lock.kicad_happy.commit
        if ($LASTEXITCODE -ne 0) { throw "git checkout kicad-happy $($lock.kicad_happy.commit) failed" }
    }
} finally {
    $env:GIT_TERMINAL_PROMPT = $prevGitPrompt
}
if ((git -C $kh rev-parse HEAD) -ne $lock.kicad_happy.commit) { throw "kicad-happy is not at the pinned commit" }

function Fetch($url, $dest, $sha) {
    if ((Test-Path $dest) -and ((Get-FileHash $dest -Algorithm SHA256).Hash.ToLower() -eq $sha)) { return }
    New-Item -ItemType Directory -Force (Split-Path $dest) | Out-Null
    Invoke-WebRequest -Uri $url -OutFile $dest -UseBasicParsing -TimeoutSec 120
    $got = (Get-FileHash $dest -Algorithm SHA256).Hash.ToLower()
    if ($got -ne $sha) { Remove-Item $dest -Force; throw "SHA-256 mismatch for $url" }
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
        $zip = Join-Path ([IO.Path]::GetTempPath()) "kai-jre.zip"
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
        }
        Remove-Item $zip -Force
        if (Test-Path -LiteralPath $moved.Path) { Remove-Aside $moved }
    }
}

Step "materialize native PATH launcher (bin/kai.exe)"
& $venvPy -X utf8 -c "from pathlib import Path; from kai.integrate import ensure_bin_launcher; print(ensure_bin_launcher(Path(r'$wb')))"
if ($LASTEXITCODE -ne 0) { throw "failed to materialize bin/kai.exe" }

Step "verify single-source entry skill (skills/kicad-verify-route/SKILL.md)"
if (-not (Test-Path -LiteralPath "$wb\skills\kicad-verify-route\SKILL.md")) {
    throw "missing Git-tracked entry skill: $wb\skills\kicad-verify-route\SKILL.md"
}

if ($WithNative -or $RequireNative) {
    Step "native PCB kernels (opt-in MSVC x64: geodesic, route)"
    foreach ($op in "geodesic", "route") {
        & $venvPy -X utf8 -m kai.pcb_native.build --operation $op --register
        if ($LASTEXITCODE -ne 0) {
            if ($RequireNative) { throw "native $op kernel build/registration failed" }
            Write-Warning "native $op kernel build skipped/failed (MSVC x64 Build Tools may be absent); grid router stays disabled."
        }
    }
}

function Invoke-Integrate([string]$target) {
    $argsList = @("-X", "utf8", "-m", "kai", "integrate", "install", $target)
    & $venvPy @argsList
    if ($LASTEXITCODE -ne 0) { throw "kai integrate install $target failed" }
}

if ($GlobalSkill) { Step "integrate global entry skill"; Invoke-Integrate "skill" }
if ($AddToPath) { Step "integrate user PATH"; Invoke-Integrate "path" }

Step "doctor"
& $venvPy -X utf8 -m kai doctor
exit $LASTEXITCODE
