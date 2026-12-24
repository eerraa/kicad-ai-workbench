#!/usr/bin/env pwsh
# kai: KiCad verification / routing workbench entry point.
# Runs the `kai` package in the shared venv in UTF-8 mode (Korean Windows
# locales otherwise decode tool output as cp949).
$wb = Split-Path -Parent $MyInvocation.MyCommand.Path
& "$wb\.venv\Scripts\python.exe" -I -X utf8 -m kai @args
exit $LASTEXITCODE
