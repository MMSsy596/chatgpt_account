@echo off
chcp 65001 >nul
set "DIR=%~dp0"
where pythonw >nul 2>&1 || where pyw >nul 2>&1 || where python >nul 2>&1
if errorlevel 1 (
    echo [LOI] May nay chua cai Python 3.10+ hoac chua them vao PATH.
    echo Vui long tai tai https://www.python.org/downloads/ va tich "Add Python to PATH".
    pause
    exit /b 1
)
wscript.exe "%DIR%KhoiDongAn.vbs" %*
exit /b 0
