@echo off
cd /d "%~dp0"
chcp 65001 >nul
title Codex Manager

set "TARGET_VBS=%~dp0KhoiDongAn.vbs"
if not exist "%TARGET_VBS%" (
    if exist "%~dp0codex\KhoiDongAn.vbs" (
        set "TARGET_VBS=%~dp0codex\KhoiDongAn.vbs"
    ) else (
        echo [LOI] Khong tim thay file KhoiDongAn.vbs
        pause
        exit /b 1
    )
)

where pythonw >nul 2>nul || where pyw >nul 2>nul || where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [INFO] May nay chua cai Python 3.10+. Dang mo Setup.bat de tu dong kiem tra & cai dat...
    if exist "%~dp0Setup.bat" (
        call "%~dp0Setup.bat"
    ) else (
        echo [LOI] Khong tim thay Setup.bat. Vui long cai Python 3.10+ va tich "Add Python to PATH".
        pause
        exit /b 1
    )
    exit /b %errorlevel%
)

wscript.exe "%TARGET_VBS%" %*
if %errorlevel% neq 0 pause
