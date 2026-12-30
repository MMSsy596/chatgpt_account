@echo off
chcp 65001 >nul
set "DIR=%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
  "$lnk = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\CodexAccountManager.lnk';" ^
  "$vbs = Join-Path '%DIR%' 'KhoiDongAn.vbs';" ^
  "$sh = New-Object -ComObject WScript.Shell;" ^
  "$s = $sh.CreateShortcut($lnk);" ^
  "$s.TargetPath = 'wscript.exe';" ^
  "$s.Arguments = '\"' + $vbs + '\" --no-browser';" ^
  "$s.WorkingDirectory = '%DIR%';" ^
  "$s.Description = 'Codex Account Manager (chay an CMD)';" ^
  "$s.Save();" ^
  "Write-Host '[OK] Da bat khoi dong cung Windows (an CMD).' -ForegroundColor Green;" ^
  "Write-Host ('     Shortcut: ' + $lnk) -ForegroundColor DarkGray"
pause
