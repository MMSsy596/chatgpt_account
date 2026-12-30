param(
    [string]$RepoUrl = "https://github.com/MMSsy596/chatgpt_account.git",
    [string]$Branch = "main",
    [string]$InstallDir = (Join-Path ([Environment]::GetFolderPath('Desktop')) 'codex-account-manager')
)

$ErrorActionPreference = 'Stop'

if (-not $RepoUrl) {
    $RepoUrl = (Read-Host "Nhap URL Git repo (vd: https://github.com/<user>/<repo>.git)").Trim()
}
if (-not $RepoUrl) {
    throw "Thieu URL Git repo."
}

Write-Host "=============================================" -ForegroundColor Cyan
Write-Host "  CAI NHANH CODEX ACCOUNT MANAGER TU GIT" -ForegroundColor Cyan
Write-Host "=============================================" -ForegroundColor Cyan
Write-Host "Repo:    $RepoUrl" -ForegroundColor DarkGray
Write-Host "Thu muc: $InstallDir" -ForegroundColor DarkGray

$git = Get-Command 'git' -ErrorAction SilentlyContinue
if (-not $git) {
    $wg = Get-Command 'winget' -ErrorAction SilentlyContinue
    if ($wg) {
        Write-Host "[INFO] Chua co Git. Dang cai Git.Git bang winget..." -ForegroundColor Yellow
        & $wg.Source install -e --id Git.Git --scope user --accept-package-agreements --accept-source-agreements
        $env:Path = [System.Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [System.Environment]::GetEnvironmentVariable('Path', 'User')
        $git = Get-Command 'git' -ErrorAction SilentlyContinue
    }
}

if (-not $git) {
    throw "May chua co Git. Hay cai Git (https://git-scm.com/download/win) roi chay lai."
}

if (Test-Path -LiteralPath (Join-Path $InstallDir '.git')) {
    Write-Host "[INFO] Da ton tai repo. Dang cap nhat (git pull)..." -ForegroundColor Cyan
    Push-Location -LiteralPath $InstallDir
    try {
        & $git.Source pull --ff-only
    } finally {
        Pop-Location
    }
} elseif (Test-Path -LiteralPath $InstallDir) {
    throw "Thu muc dich da ton tai nhung khong phai git repo: $InstallDir"
} else {
    Write-Host "[INFO] Dang clone repo..." -ForegroundColor Cyan
    & $git.Source clone --branch $Branch $RepoUrl $InstallDir
}

$setup = Join-Path $InstallDir 'setup.ps1'
if (Test-Path -LiteralPath $setup) {
    & $setup
} else {
    Write-Host "[OK] Da tai xong vao: $InstallDir" -ForegroundColor Green
}
