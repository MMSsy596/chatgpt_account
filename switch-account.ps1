param(
    [switch]$Next,
    [string]$Account
)

$ErrorActionPreference = 'Stop'

# Ensure UTF-8 console output so Unicode folder names display properly
try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

$accountsRoot = $PSScriptRoot
$codexDir = Join-Path $env:USERPROFILE '.codex'
$activeAuth = Join-Path $codexDir 'auth.json'
$backupAuth = Join-Path $codexDir 'auth.json.bak'
$tempAuth = Join-Path $codexDir 'auth.json.tmp'

function Get-FileSha256 {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        $hashBytes = $sha.ComputeHash($stream)
        return ([System.BitConverter]::ToString($hashBytes) -replace '-', '')
    } finally {
        $stream.Dispose()
        $sha.Dispose()
    }
}

function Test-ValidJsonFile {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    $item = Get-Item -LiteralPath $Path
    if ($item.Length -le 0) { return $false }
    try {
        $raw = Get-Content -LiteralPath $Path -Raw -Encoding UTF8
        $null = $raw | ConvertFrom-Json
        return $true
    } catch {
        return $false
    }
}

function Get-Accounts {
    $dirs = Get-ChildItem -LiteralPath $accountsRoot -Directory | Sort-Object Name
    $list = @()
    foreach ($d in $dirs) {
        $authPath = Join-Path $d.FullName 'auth.json'
        if (Test-Path -LiteralPath $authPath -PathType Leaf) {
            $item = Get-Item -LiteralPath $authPath
            $list += [PSCustomObject]@{
                Name         = $d.Name
                FolderPath   = $d.FullName
                AuthPath     = $authPath
                Size         = $item.Length
                LastModified = $item.LastWriteTime
                Hash         = (Get-FileSha256 $authPath)
            }
        }
    }
    return $list
}

function Switch-ToAccount {
    param([PSCustomObject]$TargetAccount)

    if (-not (Test-ValidJsonFile $TargetAccount.AuthPath)) {
        Write-Host ""
        Write-Host "[LOI] File auth.json cua '$($TargetAccount.Name)' rong hoac khong phai JSON hop le!" -ForegroundColor Red
        return $false
    }

    if (-not (Test-Path -LiteralPath $codexDir -PathType Container)) {
        New-Item -ItemType Directory -Path $codexDir -Force | Out-Null
    }

    # Backup current active auth.json before overwriting
    if (Test-Path -LiteralPath $activeAuth -PathType Leaf) {
        Copy-Item -LiteralPath $activeAuth -Destination $backupAuth -Force
    }

    try {
        # Copy to temp file first, then atomically replace active auth.json
        Copy-Item -LiteralPath $TargetAccount.AuthPath -Destination $tempAuth -Force
        $tempHash = Get-FileSha256 $tempAuth
        if ($tempHash -ne $TargetAccount.Hash) {
            Remove-Item -LiteralPath $tempAuth -Force -ErrorAction SilentlyContinue
            throw "Hash file tam khong khop voi file nguon."
        }
        Move-Item -LiteralPath $tempAuth -Destination $activeAuth -Force

        # Verify final file hash
        $newHash = Get-FileSha256 $activeAuth
        if ($newHash -ne $TargetAccount.Hash) {
            throw "Xac minh sau khi ghi that bai (hash khong khop)."
        }

        Write-Host ""
        Write-Host "[OK] Da chuyen sang tai khoan: $($TargetAccount.Name)" -ForegroundColor Green
        Write-Host "     Dich: $activeAuth" -ForegroundColor DarkGray
        Write-Host "     (Da backup ban cu vao auth.json.bak)" -ForegroundColor DarkGray
        return $true
    } catch {
        Remove-Item -LiteralPath $tempAuth -Force -ErrorAction SilentlyContinue
        Write-Host ""
        Write-Host "[LOI] Chuyen tai khoan that bai: $($_.Exception.Message)" -ForegroundColor Red
        return $false
    }
}

function Save-CurrentToAccount {
    param([PSCustomObject]$TargetAccount)

    if (-not (Test-ValidJsonFile $activeAuth)) {
        Write-Host ""
        Write-Host "[LOI] File $activeAuth khong ton tai hoac khong phai JSON hop le!" -ForegroundColor Red
        return $false
    }

    try {
        $srcHash = Get-FileSha256 $activeAuth
        $destTemp = "$($TargetAccount.AuthPath).tmp"
        Copy-Item -LiteralPath $activeAuth -Destination $destTemp -Force
        Move-Item -LiteralPath $destTemp -Destination $TargetAccount.AuthPath -Force
        $destHash = Get-FileSha256 $TargetAccount.AuthPath
        if ($destHash -ne $srcHash) {
            throw "Xac minh sau khi luu that bai (hash khong khop)."
        }
        Write-Host ""
        Write-Host "[OK] Da cap nhat auth.json tu .codex vao thu muc: $($TargetAccount.Name)" -ForegroundColor Green
        return $true
    } catch {
        Write-Host ""
        Write-Host "[LOI] Luu that bai: $($_.Exception.Message)" -ForegroundColor Red
        return $false
    }
}

# Non-interactive modes
$accounts = Get-Accounts
if ($accounts.Count -eq 0) {
    Write-Host "[LOI] Khong tim thay thu muc tai khoan nao co chua auth.json trong: $accountsRoot" -ForegroundColor Red
    exit 1
}

$activeHash = Get-FileSha256 $activeAuth
$currentIndex = -1
for ($i = 0; $i -lt $accounts.Count; $i++) {
    if ($activeHash -and $accounts[$i].Hash -eq $activeHash) {
        $currentIndex = $i
        break
    }
}

if ($Account) {
    $match = $accounts | Where-Object { $_.Name -eq $Account } | Select-Object -First 1
    if (-not $match) {
        Write-Host "[LOI] Khong tim thay tai khoan: $Account" -ForegroundColor Red
        exit 1
    }
    if (Switch-ToAccount $match) { exit 0 } else { exit 1 }
}

if ($Next) {
    $nextIndex = ($currentIndex + 1) % $accounts.Count
    if (Switch-ToAccount $accounts[$nextIndex]) { exit 0 } else { exit 1 }
}

# Interactive menu
while ($true) {
    $accounts = Get-Accounts
    $activeHash = Get-FileSha256 $activeAuth
    $currentIndex = -1
    for ($i = 0; $i -lt $accounts.Count; $i++) {
        if ($activeHash -and $accounts[$i].Hash -eq $activeHash) {
            $currentIndex = $i
            break
        }
    }

    Clear-Host
    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host "   XOAY TAI KHOAN CODEX (auth.json)" -ForegroundColor Cyan
    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host "Dich: $activeAuth" -ForegroundColor DarkGray
    if ($currentIndex -ge 0) {
        Write-Host "Dang dung: $($accounts[$currentIndex].Name)" -ForegroundColor Green
    } elseif ($activeHash) {
        Write-Host "Dang dung: [KHONG KHOP THU MUC NAO - co the da refresh token]" -ForegroundColor Yellow
    } else {
        Write-Host "Dang dung: [CHUA CO FILE auth.json]" -ForegroundColor Red
    }
    Write-Host ""

    for ($i = 0; $i -lt $accounts.Count; $i++) {
        $acc = $accounts[$i]
        $num = $i + 1
        $dateStr = $acc.LastModified.ToString('yyyy-MM-dd HH:mm')
        if ($i -eq $currentIndex) {
            Write-Host ("  [{0,2}] {1,-22} {2}  <-- DANG DUNG" -f $num, $acc.Name, $dateStr) -ForegroundColor Green
        } else {
            Write-Host ("  [{0,2}] {1,-22} {2}" -f $num, $acc.Name, $dateStr)
        }
    }

    Write-Host ""
    Write-Host "  [N]  Xoay nhanh sang tai khoan ke tiep" -ForegroundColor Yellow
    Write-Host "  [S]  Luu auth.json dang dung nguoc lai vao 1 thu muc" -ForegroundColor DarkYellow
    Write-Host "  [Q]  Thoat" -ForegroundColor DarkGray
    Write-Host ""

    $choice = (Read-Host "Chon so hoac phim").Trim()
    if ($choice -match '^[Qq]$' -or $choice -eq '') {
        break
    } elseif ($choice -match '^[Nn]$') {
        $nextIndex = ($currentIndex + 1) % $accounts.Count
        $null = Switch-ToAccount $accounts[$nextIndex]
        Start-Sleep -Seconds 1
    } elseif ($choice -match '^[Ss]$') {
        $pick = (Read-Host "Nhap so thu tu thu muc muon cap nhat auth.json vao").Trim()
        $idx = 0
        if ([int]::TryParse($pick, [ref]$idx) -and $idx -ge 1 -and $idx -le $accounts.Count) {
            $target = $accounts[$idx - 1]
            $confirm = (Read-Host "Ghi de auth.json trong '$($target.Name)'? (y/N)").Trim()
            if ($confirm -match '^[Yy]$') {
                $null = Save-CurrentToAccount $target
                Start-Sleep -Seconds 1
            }
        } else {
            Write-Host "[LOI] So khong hop le." -ForegroundColor Red
            Start-Sleep -Seconds 1
        }
    } else {
        $idx = 0
        if ([int]::TryParse($choice, [ref]$idx) -and $idx -ge 1 -and $idx -le $accounts.Count) {
            $target = $accounts[$idx - 1]
            $null = Switch-ToAccount $target
            Start-Sleep -Seconds 1
        } else {
            Write-Host "[LOI] Lua chon khong hop le." -ForegroundColor Red
            Start-Sleep -Seconds 1
        }
    }
}
