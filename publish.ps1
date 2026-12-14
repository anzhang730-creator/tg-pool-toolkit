<#
.SYNOPSIS
    One-click publish to GitHub.
.EXAMPLE
    .\publish.ps1 -User yourname -Repo tg-pool-toolkit
.EXAMPLE
    .\publish.ps1 -Remote https://github.com/yourname/tg-pool-toolkit.git
#>
param(
    [string]$User = "",
    [string]$Repo = "tg-pool-toolkit",
    [string]$Remote = "",
    [switch]$SkipCheck
)

$ErrorActionPreference = "Continue"
$WarningPreference = "SilentlyContinue"
[Console]::OutputEncoding = [Text.Encoding]::UTF8

function Step($n, $msg) { Write-Host "`n[$n] $msg" -ForegroundColor Cyan }
function Ok($msg)        { Write-Host "    OK  $msg" -ForegroundColor Green }
function Warn($msg)      { Write-Host "    !!  $msg" -ForegroundColor Yellow }
function Fail($msg)      { Write-Host "    XX  $msg" -ForegroundColor Red; exit 1 }

Step 1 "Environment check"

if (-not (Test-Path ".git")) { Fail "Not a git repo. Run: git init" }
Ok "git repo detected"
Ok (git --version)

$hasGh = $null -ne (Get-Command gh -ErrorAction SilentlyContinue)
if ($hasGh) { Ok "gh CLI found" } else { Warn "gh CLI not found, will use manual mode" }

Step 2 "Secret file check"

foreach ($f in @(".env", "gpt-api key.txt")) {
    if (Test-Path $f) { Fail "Sensitive file present: $f" }
}
Ok "No sensitive file in workdir"

$tracked = git ls-files
$leaked = $tracked | Where-Object { $_ -match '^\.env$|key\.txt$|\.db$|^data/' }
if ($leaked) { Fail "Tracked sensitive files: $($leaked -join ', ')" }
Ok "No sensitive files tracked ($($tracked.Count) files)"

Step 3 "Verify code"

if (-not $SkipCheck) {
    $py = if (Test-Path ".venv\Scripts\python.exe") { ".venv\Scripts\python.exe" } else { "python" }
    & $py -m compileall -q . 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "Syntax check failed" }
    Ok "Syntax check passed"

    $env:DELIVER_SECRET = "publish-check"
    $env:DELIVER_BASE = "http://127.0.0.1:8000"
    & $py smoke.py 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "Smoke test failed" }
    Ok "Smoke test passed"
} else {
    Warn "Code check skipped"
}

Step 4 "Commit state"

git add -A
$pending = git status --porcelain
if ($pending) {
    git -c user.email=dev@example.com -c user.name=Contributor commit -q -m "chore: update before publish"
    Ok "Pending changes committed"
} else {
    Ok "Working tree clean"
}

Step 5 "Configure remote"

$existing = git remote
if ($existing -contains "origin") {
    Ok ("origin exists: " + (git remote get-url origin))
} elseif ($Remote) {
    git remote add origin $Remote
    Ok "origin added: $Remote"
} elseif ($hasGh) {
    if (-not $User) {
        $User = (gh api user --jq .login 2>$null)
        if (-not $User) { Fail "Cannot detect GitHub user, pass -User" }
    }
    Write-Host "    Creating repo $User/$Repo ..."
    gh repo create "$User/$Repo" --public --source=. --remote=origin --description "Telegram pool automation toolkit" 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "Create failed, use -Remote manually" }
    Ok "Repo created and origin linked"
} else {
    Write-Host ""
    Write-Host "    Create an EMPTY repo on GitHub (no README/gitignore/license), then run:" -ForegroundColor Yellow
    Write-Host "        .\publish.ps1 -Remote https://github.com/<user>/$Repo.git" -ForegroundColor Yellow
    exit 0
}

Step 6 "Push"

$branch = git rev-parse --abbrev-ref HEAD
if ($branch -ne "main") {
    git branch -M main
    Ok "Branch renamed to main"
}

git push -u origin main 2>&1
if ($LASTEXITCODE -ne 0) { Fail "Push failed, check network or credentials" }

Step 7 "Done"

$url = (git remote get-url origin) -replace '\.git$', '' -replace '^git@github\.com:', 'https://github.com/'
Write-Host ""
Write-Host "    Repo : $url" -ForegroundColor Green
Write-Host "    CI   : $url/actions" -ForegroundColor Green
Write-Host ""