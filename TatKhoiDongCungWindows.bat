@echo off
chcp 65001 >nul
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
  "$lnk = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\CodexAccountManager.lnk';" ^
  "if (Test-Path -LiteralPath $lnk) { Remove-Item -LiteralPath $lnk -Force; Write-Host '[OK] Da tat khoi dong cung Windows.' -ForegroundColor Green } else { Write-Host '[INFO] Chua bat khoi dong cung Windows.' -ForegroundColor Yellow }"
pause
