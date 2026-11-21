$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)
$env:PYTEST_ADDOPTS = ''
$py = '.\.venv\Scripts\python.exe'
& $py -m ruff check src tests *>&1 | Out-Host
$ruff = $LASTEXITCODE
& $py -m pytest -q *>&1 | Out-Host
$tests = $LASTEXITCODE
Write-Host "`nruff=$ruff pytest=$tests"
if ($ruff -ne 0 -or $tests -ne 0) { exit 1 } else { exit 0 }
