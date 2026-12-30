param(
    [switch]$CheckOnly,
    [switch]$Full,
    [switch]$Yes
)

$ErrorActionPreference = 'Continue'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

function Refresh-SessionPath {
    $machinePath = [System.Environment]::GetEnvironmentVariable('Path', 'Machine')
    $userPath = [System.Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$machinePath;$userPath"
}

function Write-Status {
    param([string]$Label, [string]$State, [string]$Detail = '')
    $color = switch ($State) {
        'OK'        { 'Green' }
        'INSTALLED' { 'Cyan' }
        'MISSING'   { 'Red' }
        'OPTIONAL'  { 'Yellow' }
        default     { 'Gray' }
    }
    $line = ("  [{0,-9}] {1,-22} {2}" -f $State, $Label, $Detail)
    Write-Host $line -ForegroundColor $color
}

function Get-PythonInfo {
    foreach ($cmd in @('python', 'py')) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($found) {
            try {
                $verArgs = if ($cmd -eq 'py') { @('-3', '--version') } else { @('--version') }
                $out = & $found.Source @verArgs 2>&1 | Out-String
                if ($out -match 'Python\s+(\d+)\.(\d+)') {
                    $maj = [int]$Matches[1]
                    $min = [int]$Matches[2]
                    if ($maj -gt 3 -or ($maj -eq 3 -and $min -ge 10)) {
                        return @{ Ok = $true; Path = $found.Source; Version = $out.Trim() }
                    }
                }
            } catch {}
        }
    }
    return @{ Ok = $false; Path = $null; Version = $null }
}

function Get-WingetPath {
    $wg = Get-Command 'winget' -ErrorAction SilentlyContinue
    if ($wg) { return $wg.Source }
    return $null
}

function Confirm-Action {
    param([string]$Prompt, [bool]$DefaultYes = $true)
    if ($Yes) { return $true }
    $suffix = if ($DefaultYes) { '[Y/n]' } else { '[y/N]' }
    $ans = (Read-Host "$Prompt $suffix").Trim()
    if ($ans -eq '') { return $DefaultYes }
    return ($ans -match '^[Yy]')
}

Write-Host '=============================================' -ForegroundColor Cyan
Write-Host '  KIEM TRA & CAI DAT CODEX ACCOUNT MANAGER' -ForegroundColor Cyan
Write-Host '=============================================' -ForegroundColor Cyan
Write-Host "Thu muc: $ScriptDir" -ForegroundColor DarkGray
Write-Host ''

$winget = Get-WingetPath
if ($winget) {
    Write-Status 'winget' 'OK' $winget
} else {
    Write-Status 'winget' 'OPTIONAL' 'Khong co (se huong dan cai thu cong neu thieu)'
}

# 1. Python 3.10+ (Required)
$py = Get-PythonInfo
if ($py.Ok) {
    Write-Status 'Python 3.10+' 'OK' $py.Version
} else {
    Write-Status 'Python 3.10+' 'MISSING' 'Bat buoc de chay manager.py (an CMD)'
    if (-not $CheckOnly) {
        if ($winget -and (Confirm-Action 'Tu dong cai Python 3.12 bang winget?' $true)) {
            Write-Host '  -> Dang cai Python.Python.3.12...' -ForegroundColor Cyan
            & $winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
            Refresh-SessionPath
            $py = Get-PythonInfo
            if ($py.Ok) {
                Write-Status 'Python 3.10+' 'INSTALLED' $py.Version
            } else {
                Write-Host '  [!] Da cai nhung chua nhan PATH. Hay dong cua so va chay lai Setup.bat.' -ForegroundColor Yellow
            }
        } else {
            Write-Host '  -> Tai thu cong tai: https://www.python.org/downloads/ (nho tich "Add Python to PATH")' -ForegroundColor Yellow
        }
    }
}

# 2. pythonw.exe (for hidden CMD)
$pyw = Get-Command 'pythonw' -ErrorAction SilentlyContinue
if (-not $pyw) { $pyw = Get-Command 'pyw' -ErrorAction SilentlyContinue }
if ($pyw) {
    Write-Status 'pythonw (an CMD)' 'OK' $pyw.Source
} else {
    Write-Status 'pythonw (an CMD)' 'OPTIONAL' 'Chua thay (se fallback sang python.exe an)'
}

# 3. Node.js (Optional - for Codex CLI)
$node = Get-Command 'node' -ErrorAction SilentlyContinue
if ($node) {
    $nodeVer = (& $node.Source --version 2>&1 | Out-String).Trim()
    Write-Status 'Node.js' 'OK' $nodeVer
} else {
    Write-Status 'Node.js' 'OPTIONAL' 'Can neu dung codex-auto.bat / CLI resume'
    if (-not $CheckOnly -and ($Full -or (Confirm-Action 'Cai them Node.js LTS (cho Codex CLI)?' $false))) {
        if ($winget) {
            Write-Host '  -> Dang cai OpenJS.NodeJS.LTS...' -ForegroundColor Cyan
            & $winget install -e --id OpenJS.NodeJS.LTS --scope user --accept-package-agreements --accept-source-agreements
            Refresh-SessionPath
            $node = Get-Command 'node' -ErrorAction SilentlyContinue
            if ($node) {
                $nodeVer = (& $node.Source --version 2>&1 | Out-String).Trim()
                Write-Status 'Node.js' 'INSTALLED' $nodeVer
            }
        } else {
            Write-Host '  -> Tai thu cong tai: https://nodejs.org/' -ForegroundColor Yellow
        }
    }
}

# 4. Codex CLI (Optional)
$codex = Get-Command 'codex' -ErrorAction SilentlyContinue
if ($codex) {
    $cVer = (& $codex.Source --version 2>&1 | Out-String).Trim()
    Write-Status 'Codex CLI' 'OK' $cVer
} else {
    Write-Status 'Codex CLI' 'OPTIONAL' 'Can neu dung codex-auto.bat / CLI resume'
    $npm = Get-Command 'npm' -ErrorAction SilentlyContinue
    if (-not $CheckOnly -and $npm -and ($Full -or (Confirm-Action 'Cai them Codex CLI (npm i -g @openai/codex)?' $false))) {
        Write-Host '  -> Dang cai @openai/codex...' -ForegroundColor Cyan
        & $npm.Source install -g @openai/codex
        Refresh-SessionPath
        $codex = Get-Command 'codex' -ErrorAction SilentlyContinue
        if ($codex) {
            $cVer = (& $codex.Source --version 2>&1 | Out-String).Trim()
            Write-Status 'Codex CLI' 'INSTALLED' $cVer
        }
    }
}

# 5. ~/.codex folder
$codexHome = Join-Path $env:USERPROFILE '.codex'
if (Test-Path -LiteralPath $codexHome -PathType Container) {
    Write-Status 'Thu muc .codex' 'OK' $codexHome
} else {
    if (-not $CheckOnly) {
        New-Item -ItemType Directory -Path $codexHome -Force | Out-Null
        Write-Status 'Thu muc .codex' 'INSTALLED' "Da tao $codexHome"
    } else {
        Write-Status 'Thu muc .codex' 'MISSING' "$codexHome (chua ton tai)"
    }
}

# 6. ChatGPT / Codex Desktop app check (info only)
$app = Get-StartApps | Where-Object { $_.Name -match '^(ChatGPT|Codex)$' } | Select-Object -First 1
if ($app) {
    Write-Status 'ChatGPT Desktop App' 'OK' $app.Name
} else {
    Write-Status 'ChatGPT Desktop App' 'OPTIONAL' 'Khong thay trong Start Menu'
}

# 7. Startup shortcut check
$startupLnk = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\CodexAccountManager.lnk'
if (Test-Path -LiteralPath $startupLnk -PathType Leaf) {
    Write-Status 'Khoi dong cung Win' 'OK' 'Da bat'
} else {
    Write-Status 'Khoi dong cung Win' 'OPTIONAL' 'Chua bat'
    if (-not $CheckOnly -and ($Full -or (Confirm-Action 'Bat khoi dong cung Windows (chay an CMD)?' $false))) {
        $vbs = Join-Path $ScriptDir 'KhoiDongAn.vbs'
        if (Test-Path -LiteralPath $vbs) {
            $sh = New-Object -ComObject WScript.Shell
            $s = $sh.CreateShortcut($startupLnk)
            $s.TargetPath = 'wscript.exe'
            $s.Arguments = '"' + $vbs + '" --no-browser'
            $s.WorkingDirectory = $ScriptDir
            $s.Description = 'Codex Account Manager (chay an CMD)'
            $s.Save()
            Write-Status 'Khoi dong cung Win' 'INSTALLED' 'Da tao shortcut Startup'
        }
    }
}

Write-Host ''
if ($CheckOnly) {
    Write-Host 'Che do kiem tra (-CheckOnly): khong thay doi he thong.' -ForegroundColor DarkGray
    if (-not $py.Ok) { exit 1 }
    exit 0
}

if ($py.Ok) {
    Write-Host 'Hoan tat! Moi truong da san sang cho Codex Account Manager.' -ForegroundColor Green
    if (Confirm-Action 'Mo Codex Account Manager ngay bay gio (an CMD)?' $true) {
        $vbs = Join-Path $ScriptDir 'KhoiDongAn.vbs'
        if (Test-Path -LiteralPath $vbs) {
            Start-Process 'wscript.exe' -ArgumentList "`"$vbs`""
        }
    }
} else {
    Write-Host 'Chua co Python 3.10+. Vui long cai Python truoc khi chay CodexManager.bat.' -ForegroundColor Red
    exit 1
}
