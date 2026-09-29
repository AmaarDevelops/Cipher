# Install Cipher Solo CLI once. Open a NEW terminal after.
#   powershell -ExecutionPolicy Bypass -File C:\oh\Cipher\install_cipher.ps1

$ErrorActionPreference = "Stop"
$cipherRoot = $PSScriptRoot
if (-not $cipherRoot) { $cipherRoot = "C:\oh\Cipher" }

$venvPy = "C:\oh\.venv\Scripts\python.exe"
$solo = Join-Path $cipherRoot "pipeline_solo.py"
$ps1Launcher = Join-Path $cipherRoot "cipher.ps1"

if (-not (Test-Path -LiteralPath $venvPy)) { Write-Error "Missing $venvPy" }
if (-not (Test-Path -LiteralPath $solo)) { Write-Error "Missing $solo" }
if (-not (Test-Path -LiteralPath $ps1Launcher)) { Write-Error "Missing $ps1Launcher" }

$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not $userPath) { $userPath = "" }
if ($userPath -notlike "*$cipherRoot*") {
    $newPath = if ($userPath.Trim()) { "$userPath;$cipherRoot" } else { $cipherRoot }
    [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
    $env:Path = "$env:Path;$cipherRoot"
    Write-Host "Added to User PATH: $cipherRoot"
} else {
    Write-Host "PATH already contains $cipherRoot"
}

$profileDir = Split-Path -Parent $PROFILE
if (-not (Test-Path $profileDir)) {
    New-Item -ItemType Directory -Path $profileDir -Force | Out-Null
}
if (-not (Test-Path $PROFILE)) {
    New-Item -ItemType File -Path $PROFILE -Force | Out-Null
}

$marker = "# >>> cipher solo >>>"
$block = @"
$marker
function cipher {
    param(
        [Parameter(Position=0, ValueFromRemainingArguments=`$true)][string[]]`$RequestParts = @(),
        [Alias('w')][string]`$Workspace = '',
        [Alias('f')][string]`$File = '',
        [switch]`$Crew
    )
    `$argsList = @()
    if (`$Workspace) { `$argsList += @('-Workspace', `$Workspace) }
    if (`$File) { `$argsList += @('-File', `$File) }
    if (`$Crew) { `$argsList += '-Crew' }
    if (`$RequestParts) { `$argsList += `$RequestParts }
    & '$ps1Launcher' @argsList
}
# <<< cipher solo <<<
"@

$existing = Get-Content -LiteralPath $PROFILE -Raw -ErrorAction SilentlyContinue
if ($existing -and $existing.Contains($marker)) {
    Write-Host "Profile already has cipher function: $PROFILE"
} else {
    Add-Content -LiteralPath $PROFILE -Value "`r`n$block`r`n" -Encoding UTF8
    Write-Host "Added cipher function to $PROFILE"
}

Write-Host ""
Write-Host "Done. Open a NEW PowerShell window, then:"
Write-Host '  cd C:\oh\myproject'
Write-Host '  cipher "your request here"'
