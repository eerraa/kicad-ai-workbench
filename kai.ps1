#!/usr/bin/env pwsh
# kai: KiCad verification / routing workbench entry point.
# Runs the `kai` package in the shared venv in UTF-8 mode (Korean Windows
# locales otherwise decode tool output as cp949).
$wb = $PSScriptRoot
$venv = Join-Path $wb '.venv'
$pin = Join-Path $venv '.kai-root'
$python = Join-Path $venv 'Scripts\python.exe'
if (!(Test-Path -LiteralPath $venv -PathType Container) -or
    ((Get-Item -Force -LiteralPath $venv).Attributes -band [IO.FileAttributes]::ReparsePoint) -or
    !(Test-Path -LiteralPath "$venv\Scripts" -PathType Container) -or
    ((Get-Item -Force -LiteralPath "$venv\Scripts").Attributes -band [IO.FileAttributes]::ReparsePoint) -or
    !(Test-Path -LiteralPath $python -PathType Leaf) -or
    !(Test-Path -LiteralPath $pin -PathType Leaf) -or
    ((Get-Item -Force -LiteralPath $pin).Attributes -band [IO.FileAttributes]::ReparsePoint) -or
    [IO.File]::ReadAllText($pin) -ne $wb) {
    [Console]::Error.WriteLine('kai: missing or moved environment. Rerun setup.ps1 in this release.')
    exit 2
}
& $python -I -B -X utf8 "$wb\src\kai\__main__.py" @args
exit $LASTEXITCODE
