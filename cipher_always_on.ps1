# Always-on Cipher phone listener for a project folder.
# Keeps cipher -Phone running; restarts if it exits.
#
#   powershell -File C:\oh\Cipher\cipher_always_on.ps1 -Workspace C:\oh\Project
#   (optional) start minimized / at login via Task Scheduler

param(
    [string]$Workspace = "",
    [string]$CipherRoot = "C:\oh\Cipher"
)

$ErrorActionPreference = "Continue"
if (-not $Workspace) { $Workspace = (Get-Location).Path }

$venvPy = "C:\oh\.venv\Scripts\python.exe"
$solo = Join-Path $CipherRoot "pipeline_solo.py"

if (-not (Test-Path $venvPy)) { Write-Host "Missing $venvPy"; exit 1 }
if (-not (Test-Path $solo)) { Write-Host "Missing $solo"; exit 1 }
if (-not (Test-Path $Workspace)) { Write-Host "Missing workspace $Workspace"; exit 1 }

Write-Host "Cipher always-on  workspace=$Workspace"
Write-Host "Ctrl+C stops the watcher (and current session)."

while ($true) {
    $env:OPENHANDS_SUPPRESS_BANNER = "1"
    $env:PYTHONPATH = $CipherRoot
    $env:CIPHER_PHONE = "1"
    Remove-Item Env:CIPHER_REQUEST -ErrorAction SilentlyContinue
    Write-Host "$(Get-Date -Format o) starting cipher --phone ..."
    & $venvPy $solo --workspace $Workspace --phone
    $code = $LASTEXITCODE
    Write-Host "$(Get-Date -Format o) cipher exited code=$code — restart in 3s"
    Start-Sleep -Seconds 3
}
