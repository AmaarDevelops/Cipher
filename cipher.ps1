# Cipher Solo launcher (ASCII only)
#   cipher
#   cipher -Phone
#   cipher "fix tests"

$ErrorActionPreference = "Continue"

$cipherRoot = $PSScriptRoot
if (-not $cipherRoot) { $cipherRoot = "C:\oh\Cipher" }

$venvPy = "C:\oh\.venv\Scripts\python.exe"
$solo = Join-Path $cipherRoot "pipeline_solo.py"
$multi = Join-Path $cipherRoot "pipeline.py"

if (-not (Test-Path -LiteralPath $venvPy)) {
    Write-Host "ERROR: Missing $venvPy"
    exit 1
}
if (-not (Test-Path -LiteralPath $solo)) {
    Write-Host "ERROR: Missing $solo"
    exit 1
}

function Test-IsPhoneFlag([string]$s) {
    if (-not $s) { return $false }
    $t = $s.Trim().ToLowerInvariant()
    # -Phone, --phone, -Phon (truncate), /phone, phone
    return ($t -match '^-{0,2}phon[e]?$' -or $t -eq '/phone' -or $t -eq 'phone')
}

$phone = $false
$crew = $false
$workspace = ""
$file = ""
$reqParts = New-Object System.Collections.Generic.List[string]

$argv = @($args)
$i = 0
while ($i -lt $argv.Count) {
    $a = [string]$argv[$i]

    if (Test-IsPhoneFlag $a) {
        $phone = $true
        $i++
        continue
    }
    $al = $a.ToLowerInvariant()
    if ($al -eq "-crew" -or $al -eq "--crew") {
        $crew = $true
        $i++
        continue
    }
    if ($al -eq "-w" -or $al -eq "--workspace" -or $al -eq "-workspace") {
        if ($i + 1 -lt $argv.Count) {
            $workspace = [string]$argv[$i + 1]
            $i += 2
            continue
        }
        Write-Host "ERROR: -w needs a path"
        exit 2
    }
    if ($al -eq "-f" -or $al -eq "--file" -or $al -eq "-file") {
        if ($i + 1 -lt $argv.Count) {
            $file = [string]$argv[$i + 1]
            $i += 2
            continue
        }
        Write-Host "ERROR: -f needs a file path"
        exit 2
    }
    if ($al -eq "-h" -or $al -eq "--help" -or $al -eq "/?") {
        Write-Host "cipher [ -Phone ] [ -w path ] [ -f file ] [ request ... ]"
        exit 0
    }
    # Never treat residual phone-like tokens as the mission
    if (Test-IsPhoneFlag $a) {
        $phone = $true
        $i++
        continue
    }
    $reqParts.Add($a)
    $i++
}

$req = ($reqParts -join " ").Trim()
if (Test-IsPhoneFlag $req) {
    $phone = $true
    $req = ""
}

if (-not $req -and $file) {
    if (-not (Test-Path -LiteralPath $file)) {
        Write-Host "ERROR: File not found: $file"
        exit 1
    }
    $req = (Get-Content -LiteralPath $file -Raw -Encoding UTF8).Trim()
}

# Stale env from a previous broken run must not become the mission
$envReq = [string]$env:CIPHER_REQUEST
if ($envReq) {
    if (Test-IsPhoneFlag $envReq) {
        $phone = $true
        Remove-Item Env:CIPHER_REQUEST -ErrorAction SilentlyContinue
        if (-not $req) { $req = "" }
    } elseif (-not $req) {
        $req = $envReq.Trim()
    }
}

if (-not $workspace) {
    $workspace = (Get-Location).Path
}

$env:OPENHANDS_SUPPRESS_BANNER = "1"
$env:PYTHONPATH = $cipherRoot
if ($phone) {
    $env:CIPHER_PHONE = "1"
}

# Always clear request env before launch unless we intentionally set it
Remove-Item Env:CIPHER_REQUEST -ErrorAction SilentlyContinue

$script = $solo
if ($crew) {
    if (-not (Test-Path -LiteralPath $multi)) {
        Write-Host "ERROR: Missing $multi"
        exit 1
    }
    $script = $multi
}

$mode = if ($crew) { "crew" } elseif ($phone -and -not $req) { "phone" } elseif ($req) { "solo" } else { "interactive" }
Write-Host "cipher  $workspace$(if ($phone) { '  [phone]' })"

$pyArgs = New-Object System.Collections.Generic.List[string]
$pyArgs.Add($script)
$pyArgs.Add("--workspace")
$pyArgs.Add($workspace)
if ($phone) {
    $pyArgs.Add("--phone")
}
if ($req) {
    # Prefer argv positional — do NOT use CIPHER_REQUEST for flags
    $pyArgs.Add($req)
}

& $venvPy @pyArgs
exit $LASTEXITCODE
