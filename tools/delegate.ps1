param(
  [Parameter(Mandatory = $true)][string]$Brief,
  [Parameter(Mandatory = $true)][string]$Out,
  [string]$Model = 'google/gemini-3.8-flash',
  [string]$Variant = 'medium',
  [int]$TimeoutMin = 45,
  [int]$Attempts = 2
)
# Delegation runner: MODEL-PINNED. A task runs only on the model named in $Model.
# There is deliberately NO fallback route: a run must never be rerouted to another model
# (the banned substitute is opencode-go/gemini-4-argon). See AGENTS.md "Delegation rules".
# If the named model is unavailable the run fails, and the orchestrator either reports the
# failure or does the work directly.
$ErrorActionPreference = 'Continue'
$repo = 'F:\AOS-Humanizer'
$relay = 'C:\Users\Mohammed\.dsh\skills\opencode-delegate\scripts\relay.mjs'
New-Item -ItemType Directory -Force -Path $Out | Out-Null

for ($attempt = 1; $attempt -le $Attempts; $attempt++) {
    $useModel = $Model
    $log = Join-Path $Out ("attempt-{0}.log" -f $attempt)
    Write-Host "[delegate] attempt $attempt model=$useModel brief=$Brief"
    $relayArgs = @($relay, '--brief', $Brief, '--model', $useModel, '--cd', $repo,
                   '--timeout', "${TimeoutMin}m", '--out-dir', $Out)
    if ($Variant) { $relayArgs += @('--variant', $Variant) }
    if (Test-Path (Join-Path $Out 'result.json')) { Remove-Item (Join-Path $Out 'result.json') -Force }
    & node @relayArgs *>&1 | Tee-Object -FilePath $log | Select-Object -Last 25
    $resultPath = Join-Path $Out 'result.json'
    if (-not (Test-Path $resultPath)) {
        Write-Host "[delegate] no result.json on attempt $attempt"
        Start-Sleep -Seconds 20
        continue
    }
    $result = Get-Content $resultPath -Raw | ConvertFrom-Json
    if ($result.status -in @('ok','completed')) {
        Write-Host "[delegate] SUCCESS model=$useModel attempt=$attempt"
        exit 0
    }
    if ($result.model -and $result.model -ne $useModel) {
        Write-Host "[delegate] VIOLATION: run reported model=$($result.model) but model=$useModel was pinned; aborting"
        exit 2
    }
    Write-Host "[delegate] attempt $attempt status=$($result.status) exit=$($result.exitCode)"
    Start-Sleep -Seconds 25
}
Write-Host "[delegate] FAILED after retries: $Brief"
exit 1
